# VidGen render device

Turns your computer into a **render device** for the VidGen team: it takes Video Studio renders from the site, renders
them on your machine (browser + GPU + ffmpeg) and sends the video back. It works from any network — your computer only
makes outgoing HTTPS requests; nothing needs to be opened or forwarded.

> This repository holds only the render code. It is published automatically from the main (private) project — please
> don't open pull requests here.

## Requirements

- macOS on Apple Silicon (M1–M4) or Windows 10/11
- Python 3.12 or newer, git, ffmpeg
  - macOS: `brew install python git ffmpeg`
  - Windows: install Python from python.org (tick "Add to PATH"), Git for Windows, and ffmpeg (e.g. `winget install ffmpeg`)
- A VidGen team login (to get the pairing code)

## Start

1. On the site open **Render devices → Add device** and keep the 8-letter code (valid 10 minutes).
2. In a terminal:

   macOS:
   ```
   git clone https://github.com/shams-me/vidgen-render-device.git
   cd vidgen-render-device
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r render_device/requirements.txt
   python -m playwright install chromium
   python -m render_device
   ```

   Windows (PowerShell):
   ```
   git clone https://github.com/shams-me/vidgen-render-device.git
   cd vidgen-render-device
   py -m venv .venv; .venv\Scripts\Activate.ps1
   pip install -r render_device\requirements.txt
   python -m playwright install chromium
   python -m render_device
   ```

3. A page opens at http://127.0.0.1:8191 — type the code and a name for this computer → **Connect**. It appears in the
   site's list and starts taking renders. Keep the terminal window open while you want to render.

Next time just `cd vidgen-render-device`, activate the venv and run `python -m render_device`.

## Update

When the site or the local page says **update required**:
```
git pull
pip install -r render_device/requirements.txt
```
then start it again.

## Pause / stop

- **Pause** on the local page (or on the site): no new renders; the current one finishes.
- Close the terminal (or Ctrl+C) to stop.
- Remove the device on the site to disconnect it for good. To pair again, delete the settings folder:
  macOS `~/Library/Application Support/VidgenRenderDevice`, Windows `%APPDATA%\VidgenRenderDevice`.

## What it does on your computer

- Downloads the scene of the video being rendered, the 3D models it uses and the Studio libraries into the settings
  folder above (models are kept as a cache; delete the folder any time).
- Runs the scene in a headless Chromium that can only read that scene's folder, encodes the video with ffmpeg
  (macOS: Apple VideoToolbox), uploads it, and deletes the job files.
- Stores its device token in the settings folder, readable only by your user.

You can see the scenes and videos it renders — the team only adds computers of people it trusts.
