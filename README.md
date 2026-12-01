# POLARIS

Closed-loop digital twin for India's Antarctic stations, **Bharati** and **Maitri**, commanded from NCPOR Goa. Smart India Hackathon 2026, problem statement 26060.

The edge station runs a thermal, fuel, and microgrid simulation. The twin scores that stream, applies Antarctic operating rules with citations, and the command UI shows the live station, the fleet, and a spoken brief.

Bharati is the coastal station in the Larsemann Hills (69.41°S, 76.20°E). Maitri is the inland station in the Schirmacher Oasis (70.77°S, 11.73°E), about 3,100 km away. One ship and one satellite link serve both.

## What you can do

- Watch Bharati and Maitri from one desk: habitat temperature, wind, fuel days, and the satellite link.
- Compare the two stations and see which is warmer and which has more fuel.
- Inject a blizzard, a resupply delay, polar night, a microgrid failure, or a degraded satellite link, then read the prescribed action and the regulation it came from.
- Replay the 5 August 2018 Bharati blizzard.
- Ask Polar, by voice or by text, for fuel, weather, the August fifth replay, or a situation report.

Plant numbers (tank liters, burn rate, generator load) are a modeled station, not a published dipstick. Weather can be the built-in climate or an Open-Meteo forecast when that feed is reachable. The August 2018 replay is the historical case.

## Architecture

```mermaid
flowchart LR
  Edge["Edge simulator"] -->|"satellite delay"| Twin["Twin engine"]
  Twin -->|"WebSocket telemetry"| UI["Command UI"]
  Twin --> SQLite["SQLite history and incident log"]
  Twin --> SOP["SOP citations"]
  UI --> Voice["Voice sidecar"]
  Voice --> Twin
```

| Service | Local port | Role |
|---|---|---|
| `station-mock-server` | 8001 | Physics, scenarios, voyage clock, weather poll |
| `twin-backend` | 8000 | Ingest, anomaly score, nowcast, SOP, history |
| `voice-backend` | 8002 | Speech, retrieval, station orders |
| `frontend` | 5173 | Overview, fleet, analytics, mission control |

The browser talks only to the twin and the voice service. The twin calls the edge.

## Repository

| Path | What it is |
|---|---|
| `frontend/` | React, Vite, and the 3D station |
| `station-mock-server/` | Antarctic edge simulator |
| `twin-backend/` | Intelligence layer and model artifacts |
| `voice-backend/` | Polar voice sidecar |
| `datasets/` | Station specs, hazard logs, climate archives, and the 2018 replay |
| `scripts/` | Dataset build, Postgres ingest, and weather fetch |
| `render.yaml` | Free Render blueprint for the three Python services |
| `vercel.json` | Production build of the command UI |
| `DEMO_SCRIPT.md` | Six-minute rehearsal |
| `digital_twin_knowledge_base.md` | Facts the voice and the analysis desk search |
| `papers_reading_guide.md` | Reading notes for the research set |

`digital_twin_research_papers/`, `official_station_advisories/`, and `tier2/` are reference documents. They are not loaded at runtime. Live weather polls and `datasets/unified_db/` are generated and are not committed.

## Run locally

Use Python 3.11 or 3.12. From the repo root, four terminals:

```bash
cd station-mock-server
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8001
```

```bash
cd twin-backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

```bash
cd voice-backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn main:app --host 127.0.0.1 --port 8002
```

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173.

Put `GROQ_API_KEY` in `voice-backend/.env` if you want cloud speech and spoken answers. Without it, the dock still answers from the local desk. SOP cards use the excerpts in the repo. Set `SUPABASE_URL` and `SUPABASE_KEY` in `twin-backend/.env` only if those cards should come from Supabase.

On a laptop with 8 hardware threads or fewer, the 3D view drops shadows, bloom, and most of the snow so the scene stays interactive.

Retrain the forecast with `pip install -r twin-backend/requirements-train.txt` and `python train_nowcast.py` inside `twin-backend/`. The running service does not need PyTorch. It reads the saved LSTM weights directly and the scikit-learn heads beside them.

## Deployed

The command UI is on Vercel. The three Python services are one Render blueprint.

| Piece | Address |
|---|---|
| Command UI | https://polaris-green-zeta.vercel.app |
| Twin | https://polaris-twin-engine.onrender.com |
| Voice | https://polaris-voice-ops.onrender.com |
| Edge | https://polaris-station-edge.onrender.com |

Free Render services sleep after 15 minutes with no visitors and take about a minute to wake. Vercel needs these production variables, with no trailing slash, set before the build:

- `VITE_TWIN_ENGINE_URL` = the twin address
- `VITE_VOICE_URL` = the voice address

`GROQ_API_KEY` belongs on the voice service only. The blueprint wires the edge address into the twin and the twin address into the voice.

## Models

The twin loads three committed artifacts from `twin-backend/artifacts/`:

- An isolation forest, used as a trace. Live severity comes from the SOP rules.
- A small LSTM nowcast for the next 6 hours of gust, wind, temperature, and lockout probability. Bharati's recorded winner is LSTM2. Maitri's is LSTM.
- Random-forest heads for wind, temperature, and the 23-knot lockout, blended with the LSTM when both are loaded.

Outdoor work locks at 23 knots, the IMD blowing-snow threshold. Helicopter operations lock at 40 knots. A structural lockdown is the 60-knot rule.
