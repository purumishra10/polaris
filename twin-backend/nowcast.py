"""6-hour weather nowcast: LSTM/BiLSTM gust + RF lockout probability.

Predictions are reconciled against live sensors so gust >= wind, lockout
probability cannot say CLEAR while gust is already 23 kt, and a WATCH cannot
override an SOP structural lockdown.
"""
from __future__ import annotations

import json
import logging
import math
import pickle
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from weather_features import (
    HELI_KT,
    LOCKOUT_KT,
    SEQ_LEN,
    TABULAR_FEATURES,
    rows_from_hourly_tail,
)

BLEND_RF = 0.65
BLEND_LSTM = 0.35

log = logging.getLogger("polaris.nowcast")

NEIGHBOR = {
    "BHARATI": "PROGRESS",
    "MAITRI": "NOVOLAZAREVSKAYA",
}

WATCH_P = 0.45
IMMINENT_P = 0.70


def _hourly_rows(tail: dict[str, Any] | list | None) -> list[dict[str, Any]]:
    if not tail:
        return []
    if isinstance(tail, list):
        return [r for r in tail if isinstance(r, dict)]
    times = tail.get("time") or []
    rows = []
    for i, t in enumerate(times):
        def at(key: str, *alts: str):
            for k in (key, *alts):
                series = tail.get(k)
                if isinstance(series, list) and i < len(series) and series[i] is not None:
                    return series[i]
            return None

        rows.append(
            {
                "time": t,
                "temp_c": at("temperature_2m", "temp_c"),
                "wind_kn": at("wind_speed_10m", "wind_kn"),
                "gust_kn": at("wind_gusts_10m", "gust_kn"),
                "pres_hpa": at("surface_pressure", "pres_hpa"),
                "rh": at("relative_humidity_2m", "rh_pct", "rh"),
                "dni": at("shortwave_radiation", "direct_normal_irradiance", "dni"),
                "snow": at("snowfall", "snow"),
                "wdir": at("wind_direction_10m", "wdir"),
            }
        )
    return rows


def _load_checkpoint(path: Path) -> dict[str, Any]:
    """Read a torch.save checkpoint. Weights are stored as numpy arrays."""
    try:
        import torch

        bundle = torch.load(path, map_location="cpu", weights_only=False)
    except Exception:  # noqa: BLE001
        with zipfile.ZipFile(path) as archive:
            name = next(item for item in archive.namelist() if item.endswith("data.pkl"))
            bundle = pickle.loads(archive.read(name))
    state = bundle.get("state_dict") or {}
    bundle["state_dict"] = {
        key: np.asarray(value, dtype=np.float32) for key, value in state.items()
    }
    return bundle


def _softplus(value: float) -> float:
    if value > 20.0:
        return value
    return math.log1p(math.exp(value))


def _sigmoid_vec(value: np.ndarray) -> np.ndarray:
    clipped = np.clip(value, -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-clipped))


class _SeqNet:
    """LSTM nowcast without a torch install. Same cell, gates, and head as training."""

    def __init__(self, bundle: dict[str, Any]):
        self.state = bundle["state_dict"]
        self.seq_len = int(bundle["seq_len"])
        self.layers = int(bundle["layers"])
        self.bidirectional = bool(bundle["bidirectional"])
        self.mean = np.asarray(bundle["scaler_mean"], dtype=np.float32)
        self.scale = np.asarray(bundle["scaler_scale"], dtype=np.float32)
        self.scale[self.scale == 0] = 1.0

    def _direction(self, seq: np.ndarray, layer: int, reverse: bool) -> np.ndarray:
        suffix = "_reverse" if reverse else ""
        weight_ih = self.state[f"rnn.weight_ih_l{layer}{suffix}"]
        weight_hh = self.state[f"rnn.weight_hh_l{layer}{suffix}"]
        bias_ih = self.state[f"rnn.bias_ih_l{layer}{suffix}"]
        bias_hh = self.state[f"rnn.bias_hh_l{layer}{suffix}"]
        hidden = bias_hh.shape[0] // 4
        state_h = np.zeros(hidden, dtype=np.float32)
        state_c = np.zeros(hidden, dtype=np.float32)
        outputs = np.empty((seq.shape[0], hidden), dtype=np.float32)
        for step in range(seq.shape[0]):
            gates = seq[step] @ weight_ih.T + bias_ih + state_h @ weight_hh.T + bias_hh
            gate_i, gate_f, gate_g, gate_o = np.split(gates, 4)
            state_c = _sigmoid_vec(gate_f) * state_c + _sigmoid_vec(gate_i) * np.tanh(gate_g)
            state_h = (_sigmoid_vec(gate_o) * np.tanh(state_c)).astype(np.float32)
            outputs[step] = state_h
        return outputs

    def _layer(self, seq: np.ndarray, layer: int) -> np.ndarray:
        forward = self._direction(seq, layer, reverse=False)
        if not self.bidirectional:
            return forward
        backward = self._direction(seq[::-1], layer, reverse=True)[::-1]
        return np.concatenate([forward, backward], axis=1)

    def predict(self, seq: np.ndarray) -> tuple[float, float, float, float]:
        seq = np.asarray(seq, dtype=np.float32)
        if seq.shape[0] < self.seq_len:
            pad = np.repeat(seq[:1], self.seq_len - seq.shape[0], axis=0)
            seq = np.concatenate([pad, seq], axis=0)
        seq = seq[-self.seq_len :]
        flat = seq.reshape(1, -1)
        scaled = ((flat - self.mean) / self.scale).astype(np.float32)
        hidden_seq = scaled.reshape(self.seq_len, -1)
        for layer in range(self.layers):
            hidden_seq = self._layer(hidden_seq, layer)
        last = hidden_seq[-1]
        activated = np.maximum(last @ self.state["head.0.weight"].T + self.state["head.0.bias"], 0.0)
        raw = activated @ self.state["head.3.weight"].T + self.state["head.3.bias"]
        wind = float(raw[1])
        gust = wind + _softplus(float(raw[0]))
        temp = float(raw[2])
        probability = float(_sigmoid(float(raw[3])))
        return gust, wind, temp, probability


def _sigmoid(x: float) -> float:
    x = max(-40.0, min(40.0, float(x)))
    return 1.0 / (1.0 + math.exp(-x))


def _parse_hour(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).replace("Z", "")[:16]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _open_meteo_next6_gust(
    rows: list[dict[str, Any]],
    now_gust: float,
    now_iso: str | None = None,
) -> tuple[float, int]:
    now = _parse_hour(now_iso)
    if now is None:
        return now_gust, 0
    end = now + timedelta(hours=6)
    gusts = [now_gust]
    for row in rows:
        stamp = _parse_hour(row.get("time"))
        if stamp is None or stamp < now or stamp > end:
            continue
        try:
            gusts.append(float(row.get("gust_kn") or row.get("wind_kn") or 0))
        except (TypeError, ValueError):
            continue
    return max(gusts), max(0, len(gusts) - 1)


def reconcile(
    *,
    now_wind: float,
    now_gust: float,
    now_temp: float,
    gust_hat: float,
    wind_hat: float,
    temp_hat: float,
    p23: float,
) -> dict[str, Any]:
    """Force physical + SOP consistency with sensors."""
    now_gust = max(now_gust, now_wind)
    wind_hat = max(0.0, wind_hat)
    gust_hat = max(gust_hat, wind_hat, now_wind * 0.5)
    # 6h max can fall, but not below a collapsing-now floor of 0
    p23 = min(1.0, max(0.0, p23))
    p_from_gust = _sigmoid((gust_hat - LOCKOUT_KT) / 4.0)
    p23 = max(p23, 0.55 * p_from_gust)
    if now_gust >= LOCKOUT_KT:
        p23 = max(p23, 0.92)
    if gust_hat < 16 and now_gust < 16:
        p23 = min(p23, 0.22)
    p40 = _sigmoid((gust_hat - HELI_KT) / 5.0)
    if now_gust >= HELI_KT:
        p40 = max(p40, 0.9)

    if now_gust >= 60 or now_wind > 60:
        status = "ACTIVE"
        hazard = "BLIZZARD"
    elif now_gust >= LOCKOUT_KT:
        status = "ACTIVE"
        hazard = "WIND"
    elif p23 >= IMMINENT_P or gust_hat >= 32:
        status = "IMMINENT"
        hazard = "WIND"
    elif p23 >= WATCH_P or gust_hat >= LOCKOUT_KT:
        status = "WATCH"
        hazard = "WIND"
    else:
        status = "CLEAR"
        hazard = "NONE"

    actions: list[str] = []
    if status == "ACTIVE" and now_gust >= 60:
        actions = [
            "Maintain exterior hatch lockdown",
            "Abort outdoor sorties",
            "Keep external weather sensors stowed",
        ]
    elif status == "ACTIVE":
        actions = [
            "Outdoor lockout in force (gust ≥ 23 kt)",
            "Hold field parties",
            "Review heli / convoy gates",
        ]
    elif status == "IMMINENT":
        actions = [
            "Prepare outdoor stow sequence",
            "Account for field personnel",
            "Do not start new sorties",
        ]
    elif status == "WATCH":
        actions = [
            "Watch outdoor lockout within 6 h",
            "Brief field parties on return criteria",
        ]

    return {
        "hazard": hazard,
        "status": status,
        "eta_minutes": 360.0 if status in {"WATCH", "IMMINENT"} else None,
        "confidence": round(min(0.93, 0.55 + 0.4 * p23), 2),
        "gust_max_6h_kn": round(gust_hat, 1),
        "wind_max_6h_kn": round(wind_hat, 1),
        "temp_min_6h_c": round(temp_hat, 1),
        "p_lockout_23": round(p23, 3),
        "p_heli_40": round(p40, 3),
        "now_gust_kn": round(now_gust, 1),
        "now_wind_kn": round(now_wind, 1),
        "now_temp_c": round(now_temp, 1),
        "recommended_actions": actions,
        "horizon_hours": 6,
    }


def _head_importance(heads: dict[str, Any], top: int = 10) -> dict[str, list[dict[str, float]]]:
    out: dict[str, list[dict[str, float]]] = {}
    for name, model in heads.items():
        weights = getattr(model, "feature_importances_", None)
        if weights is None or len(weights) != len(TABULAR_FEATURES):
            continue
        ranked = sorted(zip(TABULAR_FEATURES, weights), key=lambda kv: kv[1], reverse=True)
        out[name] = [{"feature": f, "importance": round(float(w), 4)} for f, w in ranked[:top]]
    return out


def _finite(value: float) -> float | None:
    return round(float(value), 3) if math.isfinite(float(value)) else None


class NowcastEngine:
    def __init__(self, artifacts: Path) -> None:
        self.artifacts = artifacts
        self._seq: dict[str, _SeqNet] = {}
        self._lock = {}
        self._importance: dict[str, dict[str, list[dict[str, float]]]] = {}
        self._meta: dict[str, Any] = {}
        self._load()

    def _load(self) -> None:
        meta_path = self.artifacts / "nowcast_meta.json"
        if meta_path.exists():
            self._meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for station, spec in (
            ("BHARATI", "nowcast_bharati.pt"),
            ("MAITRI", "nowcast_maitri.pt"),
        ):
            path = self.artifacts / spec
            if not path.exists():
                continue
            try:
                self._seq[station] = _SeqNet(_load_checkpoint(path))
                log.info("Nowcast LSTM loaded for %s from %s", station, path.name)
            except Exception:  # noqa: BLE001
                log.exception("Failed to load nowcast for %s", station)
        try:
            import joblib

            for station in ("BHARATI", "MAITRI"):
                heads = self.artifacts / f"nowcast_{station.lower()}_heads.joblib"
                if not heads.exists():
                    continue
                loaded = joblib.load(heads)
                if isinstance(loaded, dict):
                    for model in loaded.values():
                        if hasattr(model, "n_jobs"):
                            model.n_jobs = 1
                self._lock[station] = loaded
                self._importance[station] = _head_importance(self._lock[station])
        except Exception:  # noqa: BLE001
            log.exception("Failed to load nowcast RF heads")

    def model_card(self, station_id: str) -> dict[str, Any]:
        station = str(station_id).upper()
        meta = next(
            (s for s in self._meta.get("stations") or [] if s.get("station") == station),
            {},
        )
        return {
            "station": station,
            "protocol": self._meta.get("protocol"),
            "neighbor": meta.get("neighbor") or NEIGHBOR.get(station),
            "neighbor_gust_corr": meta.get("neighbor_gust_corr"),
            "n_train": meta.get("n_train"),
            "n_test": meta.get("n_test"),
            "holdout": meta.get("holdout"),
            "horizon_h": meta.get("horizon_h"),
            "seq_len": meta.get("seq_len"),
            "winner": meta.get("winner"),
            "lock23_test_rate": meta.get("lock23_test_rate"),
            "results": meta.get("results") or [],
            "climate": meta.get("climate") or [],
            "rf_importance": self._importance.get(station, {}),
            "blend": {"rf": BLEND_RF, "lstm": BLEND_LSTM},
            "lstm_loaded": station in self._seq,
            "rf_loaded": station in self._lock,
        }

    @property
    def loaded(self) -> bool:
        return bool(self._seq or self._lock)

    def score(self, station_id: str, raw: Any) -> dict[str, Any]:
        station = str(station_id).upper()
        net = self._seq.get(station)
        weather = getattr(raw, "weather", None)
        if isinstance(weather, dict):
            wx = weather
        else:
            wx = {}
        rows = _hourly_rows(wx.get("hourly") or wx.get("hourly_tail"))
        nbr_rows = _hourly_rows(
            wx.get("neighbor_hourly") or wx.get("neighbor_hourly_tail")
        )
        now_wind = float(raw.ambient.wind_speed_knots)
        now_temp = float(raw.ambient.temp_c)
        now_gust = float(wx.get("wind_gust_knots") or now_wind)
        now_gust = max(now_gust, now_wind)

        if net is None or len(rows) < 4:
            # persistence fallback still reconciled
            return {
                **reconcile(
                    now_wind=now_wind,
                    now_gust=now_gust,
                    now_temp=now_temp,
                    gust_hat=now_gust,
                    wind_hat=now_wind,
                    temp_hat=now_temp,
                    p23=1.0 if now_gust >= LOCKOUT_KT else 0.0,
                ),
                "model": "persistence",
                "neighbor": NEIGHBOR.get(station),
                "source": "sensor-hold",
            }

        X, S = rows_from_hourly_tail(rows, nbr_rows or None)
        seq = np.nan_to_num(S[-SEQ_LEN:], nan=0.0)
        gust_hat, wind_hat, temp_hat, p_lstm = net.predict(seq)
        lstm_out = {
            "gust_max_6h_kn": _finite(gust_hat),
            "wind_max_6h_kn": _finite(wind_hat),
            "temp_min_6h_c": _finite(temp_hat),
            "p_lockout_23": _finite(p_lstm),
        }

        p_rf = p_lstm
        rf_out: dict[str, Any] | None = None
        drivers: list[dict[str, Any]] = []
        heads = self._lock.get(station)
        if heads is not None:
            try:
                xt = np.nan_to_num(X[-1:], nan=0.0)
                p_rf = float(heads["lock"].predict_proba(xt)[0, 1])
                wind_hat = float(heads["wind"].predict(xt)[0])
                temp_hat = float(heads["temp"].predict(xt)[0])
                rf_out = {
                    "wind_max_6h_kn": _finite(wind_hat),
                    "temp_min_6h_c": _finite(temp_hat),
                    "p_lockout_23": _finite(p_rf),
                }
                live_row = dict(zip(TABULAR_FEATURES, xt[0].tolist()))
                for item in (self._importance.get(station) or {}).get("lock", [])[:6]:
                    drivers.append({**item, "value": _finite(live_row.get(item["feature"], 0.0))})
            except Exception:  # noqa: BLE001
                log.exception("RF heads failed; using LSTM only")

        # Blend: LSTM owns gust; RF lock is better calibrated; never ignore LSTM p
        p23 = BLEND_RF * p_rf + BLEND_LSTM * p_lstm
        p_blend_raw = p23
        om_peak, n_future = _open_meteo_next6_gust(
            rows,
            now_gust,
            wx.get("model_time") or getattr(raw, "timestamp", None),
        )
        if n_future == 0:
            gust_hat = min(max(now_gust, 0.6 * now_gust + 0.4 * gust_hat), now_gust + 5.0)
            wind_hat = min(wind_hat, gust_hat)
            if now_gust < LOCKOUT_KT:
                p23 = min(p23, 0.2)
        elif om_peak is not None:
            gust_hat = float(np.clip(gust_hat, om_peak - 8.0, om_peak + 8.0))
            wind_hat = min(wind_hat, gust_hat)
            if om_peak < LOCKOUT_KT - 2:
                p23 = min(p23, 0.35)
            if om_peak >= LOCKOUT_KT:
                p23 = max(p23, 0.55)

        out = reconcile(
            now_wind=now_wind,
            now_gust=now_gust,
            now_temp=now_temp,
            gust_hat=gust_hat,
            wind_hat=wind_hat,
            temp_hat=temp_hat,
            p23=p23,
        )
        winner = "hybrid"
        for item in self._meta.get("stations") or []:
            if item.get("station") == station:
                winner = item.get("winner", winner)
        out.update(
            {
                "model": winner,
                "neighbor": NEIGHBOR.get(station),
                "source": "Open-Meteo hourly + proxy nowcast",
                "valid_hours": 6,
                "ensemble": {
                    "lstm": lstm_out,
                    "rf": rf_out,
                    "weights": {"rf": BLEND_RF, "lstm": BLEND_LSTM},
                    "p_blend_raw": _finite(p_blend_raw),
                    "p_final": out.get("p_lockout_23"),
                    "open_meteo_peak_kn": _finite(om_peak) if om_peak is not None else None,
                    "drivers": drivers,
                },
            }
        )
        return out


def forecast_to_proactive(forecast: dict[str, Any]) -> dict[str, Any]:
    return {
        "hazard": forecast.get("hazard") or "NONE",
        "status": forecast.get("status") or "CLEAR",
        "eta_minutes": forecast.get("eta_minutes"),
        "confidence": forecast.get("confidence") or 0.0,
        "gust_max_6h_kn": forecast.get("gust_max_6h_kn"),
        "p_lockout_23": forecast.get("p_lockout_23"),
        "recommended_actions": forecast.get("recommended_actions") or [],
        "source": forecast.get("source"),
        "model": forecast.get("model"),
        "neighbor": forecast.get("neighbor"),
    }
