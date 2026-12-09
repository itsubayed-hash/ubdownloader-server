# UB Downloader

Phone er localhost e cholano sohoj video downloader. YouTube, Facebook,
Instagram (ar yt-dlp support kore emon onno site) theke video/audio download
kora jay.

## Chalano

```sh
cd ~/projects/ubdownloader && ./run.sh
```

Tarpor phone er browser e khulo: <http://127.0.0.1:8898/>

Server bondho thakle abar `./run.sh` chalate hobe (phone reboot holeo).
Port change korte chaile: `PORT=8898 ./run.sh` (default 8898).

## Phone app (APK)

Installed app: package `com.ub.downloader` v1.0.0
(source: `~/projects/ubdownloader-app/`, repo `ubdownloader-android`).
Native app with Home/Downloads/History/Settings tabs and a share sheet
(title, thumbnail, per-quality sizes, one-tap download). App khullei
server auto-start hoy — manual `run.sh` lagbe na:

- App prothom e health check kore; server na thakle `su` diye server
  start korte try kore. Prothom bar KernelSU (com.rifsxd.ksunext) te
  **UB Downloader** app ke root Allow korte hobe, tarpor theke auto.
- Root Allow na korleo cholbe: AntiGem automation
  **"UB Downloader watchdog"**
  prottek 1 minute e server down thakle abar chalu kore dey, ar app
  oi somoy porjonto wait kore dashboard load kore.
- Settings tab er **Update yt-dlp** button diye engine (yt-dlp) update
  kore server restart kora jay — YouTube/Facebook site change hole
  download fail korle age eta try korun.

## Kivabe kaj kore

- Backend: Python stdlib HTTP server (`server.py`, 127.0.0.1 only)
- Download engine: `yt-dlp` (project er `venv/` e install kora) + `ffmpeg`
- Quality option: Best (audio shoho merge kore MP4), 720p, 480p, 360p, Audio MP3
- Download kora file gula jay: `/sdcard/Download/UBDownloader/`
  (na parile `~/projects/ubdownloader/downloads/` fallback)
- Progress page e live dekha jay, majhkhane cancel o kora jay

## Facebook / Instagram login lagle (Cookies)

Kichu Facebook/Instagram video public holeo login chara download hoy na.
Se khetre nijer browser theke cookies.txt export kore app er
"Cookies" section e bosao — server seta `cookies.txt` (chmod 600) hisebe
nicche job gulo te pathabe. Cookies karor kache pathano hoy na.

## Note

Sudhu nijer ba permission thaka video download koro. Copyright thaka
content share kora thik noy. DRM/paywall bypass kora hoy na.
