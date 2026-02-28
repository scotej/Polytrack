# PolyTrack Python Control Center

## Start
```bash
python3 main.py
```

No CLI arguments are required.

## What runs in Python
- Control center GUI (Tkinter)
- Browser run/window orchestration
- Genetic algorithm loop
- Live stats + graphs
- Save/load progress management

## Run windows
- Set `Track profile`, `Instances`, and `Browser` in the `Launch` tab.
- Click `Start Server`, then `Launch Windows`.
- Each game run opens in its own browser window (`run1`, `run2`, ...).
- Enable `Auto-start selected track` to auto-click:
- `Play` -> target track (for example `Summer 1`) -> `Play`
- Auto-start requires Selenium with a Chromium-family browser (`chrome/chromium/edge`).
- A quick instruction panel is shown in the app, and the main run window gets an in-browser helper overlay.

## Training
- Configure GA in the `Trainer` tab.
- Use `Time Scale` to reduce wall-clock evaluation delay and train faster.
- Summer 1-oriented penalties are built in (fall/off-track/depth/reset/stall/hard-fail).
- Use `Pause + Show Best` to stop training and jump back to one main run window (`run1` preference).

## Save / Load
- Use `Progress` tab.
- Snapshots are stored in:
- `progress/<track>/`
- For Summer 1: `progress/summer1/`
- Snapshot includes launch settings, GA config, best genome, trainer snapshot, and graph history.
