# babymon

A baby monitor made from things you already have: a Mac in the child's room
(camera and microphone) and an iPhone that watches the stream in Safari.
Nothing is installed on the phone.

One Python file. It captures with ffmpeg, serves a low-bitrate HLS stream,
reconnects by itself when the connection drops, sounds an alarm when the
signal is gone for too long, and beeps when something moves in the frame.

> This is a hobby tool, not a certified safety device. Do not rely on it as
> the only way of supervising a child.

## What it does

- **Video and sound** from the Mac to any phone browser that plays HLS
  natively (Safari on iPhone).
- **Automatic reconnect.** The page keeps the last picture on screen while it
  reconnects.
- **Connection alarm.** A loud repeating beep after 30 seconds without signal.
- **Motion signal.** A short double beep on the phone when the picture
  changes. It can be switched off with a button on the page.
- **Works across networks.** Starts a Cloudflare quick tunnel and prints the
  link as a QR code in the terminal.
- **Light on the network.** About 250 kbit/s by default (640 px wide, 5 frames
  per second), and an audio-only mode of about 50 kbit/s.
- **Keeps the Mac awake** while it runs.

## Requirements

- macOS (the capture uses AVFoundation). Developed on an Apple silicon
  MacBook Air.
- [ffmpeg](https://ffmpeg.org/) and, for use across networks,
  [cloudflared](https://developers.cloudflare.com/tunnel/downloads/).
- [uv](https://docs.astral.sh/uv/) to run the script (it installs the one
  Python dependency, `qrcode`, by itself). Plain `python3` also works, without
  the QR code unless you `pip install qrcode`.

```sh
brew install ffmpeg cloudflared uv
```

## Quick start

On the Mac, in the child's room:

```sh
uv run babymon.py
```

macOS asks once to let the terminal use the camera and the microphone.

The script prints a link and a QR code. Scan the code with the phone and tap
**Start**. Keep the phone on a charger with the page on screen.

Leave the lid of the Mac open (closing it puts the Mac to sleep) and turn the
screen brightness down to zero.

### Same network, no tunnel

If the phone can reach the Mac directly, skip the tunnel:

```sh
TUNNEL=0 uv run babymon.py
```

The QR code then holds the local address, `http://<mac-ip>:8080/<token>/`.
This is the more reliable way: nothing depends on the internet connection.
Guest and hotel Wi-Fi networks often keep devices from seeing each other; in
that case use the tunnel.

## Settings

Settings are environment variables:

| Variable | Default | Meaning |
|----------|---------|---------|
| `VIDEO`  | `0`     | AVFoundation camera index; `none` = audio only |
| `AUDIO`  | `0`     | AVFoundation microphone index |
| `FPS`    | `5`     | Frames per second sent to the phone |
| `WIDTH`  | `640`   | Picture width sent to the phone |
| `VKBPS`  | `200`   | Video bitrate cap, kbit/s |
| `GAIN`   | `3`     | Microphone gain (multiplier) |
| `MOTION` | `1.5`   | Motion signal threshold: percent of the frame that must change; `0` = off |
| `TUNNEL` | `1`     | `0` = do not start cloudflared |
| `PORT`   | `8080`  | Local HTTP port |

List the cameras and microphones:

```sh
ffmpeg -f avfoundation -list_devices true -i ""
```

Examples:

```sh
VIDEO=none uv run babymon.py                      # sound only, for a very slow network
FPS=2 WIDTH=480 VKBPS=80 uv run babymon.py        # lighter video
MOTION=3 uv run babymon.py                        # less sensitive motion signal
```

## The page on the phone

The status line at the top shows:

- `Live` with the time and the number of seconds in the buffer. A buffer that
  stays around 3 to 6 seconds means the network keeps up. A buffer that keeps
  falling to zero means the stream is too heavy for the network.
- `MOTION` while the picture is changing.
- `Buffering`, then `Reconnecting`, then a red `NO SIGNAL` with the alarm.

Timing: the player waits by itself for 12 seconds, then the page reconnects
from scratch every 10 seconds, and the alarm starts after 30 seconds without
signal.

The motion signal arrives before you see the movement: the signal is sent at
once, the video is 6 to 10 seconds behind.

## How it works

```
camera + mic -> ffmpeg -> HLS segments (2 s) -> small HTTP server -> cloudflared -> Safari
                   |
                   +-> tiny grayscale frames -> motion detector -> /status
```

- ffmpeg writes a rolling HLS playlist into a temporary folder. If ffmpeg
  exits, the script starts it again.
- The HTTP server only answers under a secret token in the path. The token is
  generated once and kept in `~/.babymon_token`.
- Motion detection compares 48x27 grayscale frames twice a second, taken
  before compression, so a slow network does not affect it.
- The page polls `/status` once a second and watches whether playback
  advances.

## Limitations

- **Keep the phone screen on.** With the screen locked the browser may pause
  the page, and then there is no reconnect and no alarm.
- **Delay of 6 to 10 seconds.** This comes from HLS buffering.
- **No night vision.** The Mac camera needs some light. In a dark room use a
  night light, or run audio only.
- **The tunnel link changes on every start**, and a new Cloudflare quick
  tunnel name can take several minutes to appear in DNS. Start the script
  ahead of time. It prints `THE LINK IS LIVE NOW` when the address starts to
  work.
- **Quick tunnels have no uptime guarantee.** If cloudflared exits, the script
  starts a new tunnel with a new link, which has to be opened again on the
  phone. The phone alarm tells you.
- **Test the alarm** before you rely on it: stop the script with Ctrl+C and
  check that the phone starts to beep after 30 seconds, also with the phone in
  silent mode.

## Troubleshooting

**The link gives a DNS error (`NXDOMAIN`).** The tunnel name is not published
yet. Do not restart, wait. To watch for it:

```sh
while true; do date +%T; dig +short <name>.trycloudflare.com @1.1.1.1; sleep 20; done
```

If the phone still shows the error after the name appears, switch airplane
mode on and off to clear its DNS cache.

**The local link does not open.** The network isolates devices, or the macOS
firewall blocked incoming connections for Python. Use the tunnel, or connect
both devices to a network where they can see each other.

**The picture freezes and the buffer keeps falling to zero.** Lower `FPS`,
`WIDTH` and `VKBPS`, or use `VIDEO=none`.

**ffmpeg complains about the device or the frame rate.** Check the device
indexes with the list command above and set `VIDEO` and `AUDIO`.

**Is the stream being produced?** Run this twice a few seconds apart; the
segment numbers must grow:

```sh
curl -s http://localhost:8080/$(cat ~/.babymon_token)/stream.m3u8
```

## Privacy

Anyone who has the full link, including the token, can watch and listen.
Treat the link like a password. Through the tunnel the stream passes
Cloudflare's network. To get a new token, delete `~/.babymon_token` and start
the script again.

## License

MIT, see [LICENSE](LICENSE).
