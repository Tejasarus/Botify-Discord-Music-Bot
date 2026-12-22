# Botify

Botify plays music in Discord voice channels. Search by title, paste a video link, or queue a YouTube or YouTube Music playlist.

## Commands

Botify uses the `-` prefix for all commands. Join a voice channel and type a command in a text channel to get started.

- `<argument>` indicates a required parameter.
- `[argument]` indicates an optional parameter.

### Music Playback

| Command | Alias | Description |
|---------|-------|-------------|
| `-play <song or URL>` | `-p` | Search for a song by name or queue a YouTube video or playlist. |
| `-play-next <song or URL>` | `-p-next` | Add a song to the beginning of the queue so it plays next. |
| `-pause` | | Pause the currently playing song. |
| `-resume` | | Resume the currently paused song. |
| `-stop` | `-s` | Stop playback and clear the entire queue. |
| `-next [number]` | `-n` | Skip to the next song or jump to a specific position in the queue. |
| `-back` | `-b` | Return to the previous song, including skipped songs. Stores up to five previous songs. |
| `-jump <seconds>` | | Jump forward by the specified number of seconds. |
| `-jump_back <seconds>` | | Rewind by the specified number of seconds. |
| `-loop [number]` | | Repeat the current song indefinitely or a specified number of times. |

### Queue Management

| Command | Alias | Description |
|---------|-------|-------------|
| `-queue` | `-q`, `-print` | Display the current song and upcoming queue with interactive pagination. |
| `-remove <number>` | `-r` | Remove a song from a specific position in the queue. |
| `-shuffle` | | Randomize the order of the upcoming songs. |
| `-clear` | | Clear all upcoming songs without stopping the current song. |

### Voice & Status

| Command | Description |
|---------|-------------|
| `-J` | Join your current voice channel. |
| `-L` | Leave the voice channel and clear the queue. |
| `-status` | Display voice connection status, current playback progress, and upcoming song download status. |

### Help

| Command | Description |
|---------|-------------|
| `-h` | Display the Botify command guide. |
| `-help [command]` | List available commands or display information about a specific command. |

##  Usage Examples

### Playing Music

Search for a song by name:

    -p Far Caspian Holding On

Play a song using a YouTube URL:

    -p https://www.youtube.com/watch?v=VIDEO_ID

Add a song to play immediately after the current song:

    -p-next Arctic Monkeys 505

### Managing the Queue

Display the queue:

    -q

Skip to the next song:

    -n

Jump directly to the fifth song in the queue:

    -n 5

Return to the previous song:

    -b

Remove the third song from the queue:

    -r 3

### Looping Songs

Loop the current song indefinitely:

    -loop

Repeat the current song three additional times:

    -loop 3

Add two more repetitions to the existing finite loop count:

    -loop 2

Disable looping:

    -loop 0

### Seeking

Jump forward 30 seconds:

    -jump 30

Rewind 15 seconds:

    -jump_back 15

## Playlist Support

Botify supports YouTube and YouTube Music playlists. Simply paste a playlist URL using the play command.

    -p https://www.youtube.com/playlist?list=PLAYLIST_ID

    -p https://music.youtube.com/playlist?list=PLAYLIST_ID

### Playlist Features

- Imports up to 500 songs per playlist.
- Reserves 50 additional queue slots for individual song requests.
- Retrieves playlist information in batches to reduce resource usage.
- Prepares the next song in advance for smoother playback transitions.
- Displays a single playlist confirmation instead of sending a message for every song.
- Supports shuffling, removing, and skipping individual playlist songs.
- Provides interactive queue navigation with 10 songs per page.

##  Supported Sources

| Source | Supported |
|--------|:---------:|
| YouTube Search | ✅ |
| YouTube Videos | ✅ |
| YouTube Playlists | ✅ |
| YouTube Music Playlists | ✅ |
| YouTube Live Streams | ❌ |
| Spotify | ❌ |
| SoundCloud | ❌ |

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
