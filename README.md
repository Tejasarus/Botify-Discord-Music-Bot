# Botify

Botify plays YouTube music in Discord voice channels. Search by title, paste a video link, or queue a YouTube or YouTube Music playlist. Botify imports playlist metadata in batches for up to 500 tracks and prepares the next track during playback.

## Setup

1. Install Python 3.12. On Debian or Ubuntu, install libopus0 for voice encoding.
2. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications). Enable Message Content Intent under Bot.
3. Invite the bot with View Channels, Send Messages, Embed Links, Connect and Speak permissions.
4. In PowerShell, run these commands from the repository directory. Enter your own bot token at the hidden prompt.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DISCORD_TOKEN = [System.Net.NetworkCredential]::new('', (Read-Host 'Discord bot token' -AsSecureString)).Password
.\.venv\Scripts\python.exe Botify.py
```

The token lasts for this shell session. For hosting, supply DISCORD_TOKEN through your service's secret settings. Keep credentials out of source control.

## Playback

Join a voice channel and send `-p Holding On Far Caspian` in a text channel. Use `-p-next` to put a request first, `-q` to browse the queue, and `-n 3` to skip to the third queued track. Use `-status` to check playback and `-h` for the command guide.

Spotify, SoundCloud and live streams are unsupported.

## Tests

Run `python -m unittest discover` with the virtual environment activated. Tests run without a Discord token.
