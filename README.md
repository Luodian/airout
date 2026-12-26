# airout

Send everything your Windows PC plays to an AirPlay speaker - HomePod, HomePod mini,
or a HomePod stereo pair - from the command line.

Windows has no AirPlay sender of its own, and a HomePod is not a Bluetooth speaker.
airout fills the gap with two pieces: it captures the system mix through WASAPI
loopback (no virtual sound card to install) and streams it with
[pyatv](https://pyatv.dev)'s AirPlay implementation, tuned for a live feed.

[中文说明](#中文说明)

```
  airout 0.1.0

  ▶ Living Room    00:12:41
    HomePod stereo pair, 2 speakers  <-  Speakers (Realtek Audio)

  Volume   ████████░░░░░░░░░░░░░░░░   17%   follows Windows (Windows 100 = speaker 50)
  Level    ███████████████░░░░░░░░░
  Latency  300 ms at the speaker + 24 ms here
  Health   underruns 0   packets resent 0
  This PC  muted

  + -  volume     [ ]  latency     m  mute this PC     s  stop     q  quit
```

## Install

Windows 10 or 11 and Python 3.11 or newer.

```powershell
pip install git+https://github.com/Luodian/airout
```

## Use

### The control window

![The airout control window](docs/gui.png)

```powershell
airout gui
```

One switch, a few dials, a scope and a log (the picture is `airout gui --demo`, which
makes its speakers up). `airout-gui` starts the same window without a console.

- **ENGAGE / DISENGAGE** (or Space) turns the stream on and off. Click a receiver to
  choose it, double-click to start; choosing another one while live moves the stream.
- **VOLUME** is the Windows volume, which the speaker follows. **CEILING** is the
  speaker level that Windows 100 stands for.
- **LATENCY** and **BUFFER** are the speaker-side and local buffers. Changing either
  restarts the stream, which takes about a second.
- **GAME MODE** (or `G`) switches to the shortest latency and lengthens it by itself
  where that turns out to be too short (see [Game mode](#game-mode)).
- **PC OUTPUT** lists this PC's own output devices (headphones, monitor, speakers). The
  marked one is where Windows plays, and so what goes to the receiver. Click another one
  (or press `O`) to make Windows play there instead, exactly like the taskbar's sound
  menu; a running stream follows within a second or two.
- **MUTE THE PC OUTPUT WHILE AIRPLAY IS LIVE** silences that device for as long as the
  stream is up, and only then: with it on you hear the receiver alone, with it off the
  headphones or speakers keep playing as well. It moves along when you switch devices.
- **PAIR PLAYS LEFT + RIGHT** (or `P`), under the receiver list, is for a HomePod stereo
  pair: on, the left channel goes to one speaker and the right channel to the other; off,
  one of the two plays everything. **SWAP L/R** (or `X`) exchanges the sides - a pair does
  not tell a sender which of its speakers is the left one, so try it once.
- The scope draws the newest 10 ms packet; the line under the dials shows the local
  buffer level, dropouts, packets the speaker asked for again, drift corrections and
  the CPU the whole program is using.
- Only one airout runs at a time, because two would fight over the speaker and the PC's
  mute. Starting it again brings the open window to the front; `airout stream` says that
  one is running and stops.
- If the speaker goes away, the window keeps trying to get it back, and the PC has its
  own sound again in the meantime.

To have it one click away, or running from the moment you sign in:

```powershell
airout shortcut              # desktop and Start menu
airout shortcut --startup    # also start at sign-in: minimized, streaming to the last speaker
airout shortcut --remove     # undo
```

Everything set in the window is remembered (`%APPDATA%\airout\config.json`).

### In the terminal

Run it with no arguments for the panel at the top of this page: pick a speaker with the
arrow keys, press Enter, done. The speaker and the latency you settled on are remembered.

```powershell
airout
```

Or as plain commands, for scripts and shortcuts:

```powershell
airout list                      # AirPlay speakers on your network
airout stream "Living Room"      # start streaming; part of the name is enough
airout stream living --mute-local
airout sources                   # local output devices that can be captured
```

Keys while streaming:

| Key | Does |
| --- | --- |
| `+` / `-` | volume up / down |
| `[` / `]` | latency down / up by 50 ms (the stream restarts, about a second) |
| `g` | game mode on / off |
| `m` | mute / unmute this PC's own output |
| `s` | stop and go back to the speaker list (panel only) |
| `q` or `Esc` | quit |

Options for `airout stream`:

| Option | Meaning |
| --- | --- |
| `--latency MS` | How far ahead the speaker buffers. Default 300, or what you last tuned. |
| `--game` / `--no-game` | Shortest latency, lengthened by itself on dropouts. Default: as last set. |
| `--mute-local` | Mute this PC's own speakers while streaming; restored on exit. |
| `--max-volume 1-100` | Speaker level that Windows volume 100 stands for. Default 50. |
| `--volume 0-100` | Keep the speaker at this level instead of following Windows. |
| `--one-speaker` | Stereo pair: play through one of its speakers only (see below). |
| `--swap` / `--no-swap` | Stereo pair: exchange left and right. Default: as last set. |
| `--source TEXT` | Capture this output device instead of the default one. |
| `--buffer MS` | Local jitter buffer. Default 30, or what you used last. |
| `--duration SEC` | Stop by itself after this long. |
| `--quiet` | No live status line. |

### Volume

The speaker follows the Windows volume: the volume keys on your keyboard, the taskbar
slider and the mute button all act on the AirPlay speaker. This works because loopback
capture is taken *before* Windows applies its volume, so the stream itself always
carries the full-level signal.

Windows at 100 does not mean the speaker at 100. Many outputs (HDMI monitors, DACs) sit
at 100 in Windows all the time, and a HomePod at full volume is much louder than that
ever intends. So Windows 0-100 is mapped onto 0-`--max-volume`, 50 by default.

For the same reason capture ignores the Windows volume, `--mute-local` (or `m`) can
silence the PC's own speakers without silencing the stream. Without it you hear the
sound twice: once from the PC and, a moment later, from the AirPlay speaker.

### Latency

AirPlay is a buffered protocol; there is always a delay. What can be chosen is how
large it is:

| Stage | Delay |
| --- | --- |
| WASAPI capture | about 10 ms |
| Resampling to 44.1 kHz | under 1 ms |
| airout's jitter buffer (`--buffer`) | about 25 ms |
| Speaker-side buffer (`--latency`) | 300 ms by default |

pyatv on its own asks the speaker to buffer 1500 ms, which is right for playing music
files and far too much for a live feed. airout lowers it to 300 ms and lets you tune it
while listening, with `[` and `]`. Go down until the sound starts to break up, then come
back up a step or two. The "packets resent" counter counts packets the speaker had to
ask for again; if it climbs steadily, the network is not keeping up with the latency
you chose.

A few hundred milliseconds is fine for music and podcasts. For video, use the player's
audio-delay setting to bring picture and sound back together. For games there is a mode
of its own.

### Game mode

`G` in the window or the terminal, or `airout stream --game`. It has settings of its own,
50 ms at the speaker and 25 ms here, which with the capture add up to about 85 ms instead
of 340. Switching it off brings back the ones you use for music. What you set with the
dials while it is on is remembered for game mode only.

Settings that short do not suit every PC and network, so airout watches two things:

- **Dropouts on the PC** (a game that takes all of the CPU): the second one within a
  minute widens the local buffer by 10 ms, up to 60. That happens inside the gap the
  dropout makes anyway; the stream goes on.
- **Packets lost on the network**: when the speaker has to ask for packets again in three
  different seconds out of 30, its buffer gets 50 ms more, up to 200. That restarts the
  stream, about a second of silence.

The log says so when it happens. Nothing of it is saved: the next start, or switching
game mode off and on, begins with the short settings again.

Two limits. A speaker does not report its own dropouts, so packets that arrive late
rather than never go unnoticed; if you hear gaps and the log stays quiet, press `]`. And
the 85 ms are the sum of what airout asks for - whether a speaker really plays that soon
has not been measured. For games where every hundredth of a second counts, wired
headphones remain the better choice.

## How it is built

```
Windows audio engine
   | WASAPI loopback, 10 ms packets                              capture.py
   v
downmix to stereo -> resample to 44.1 kHz -> 16-bit              resample.py
   |
   v
jitter buffer: cushion, silence on gaps, drift correction        jitter.py
   |
   v
pyatv RAOP sender: 352-frame packets, encrypted, paced           session.py, hooks.py
   |
   v
HomePod
```

`player.py` is the loop around that pipeline (commands, volume, reconnecting). The three
front ends only feed it commands and show what it reports: `ui.py` for the terminal, and
`gui.py` for the window, which talks to it through `engine.py` so that streaming has a
thread and an event loop to itself and never waits for drawing.

What was done for low latency and low overhead:

- **No fixed 1.5 s receiver buffer.** The latency the speaker is asked to keep is a
  parameter, not a constant.
- **A resampler that does not hold audio back.** General-purpose resamplers work in
  internal blocks: 10 ms goes in and nothing comes out, then 17-20 ms comes out at once.
  airout's own polyphase windowed-sinc converter returns every sample the input allows
  on every call (spurious products below -80 dB, tested).
- **Nothing stale at start-up.** Audio captured while the connection is still being set
  up is thrown away except for the newest cushion; otherwise it would be played late and
  stay late for the whole session.
- **Clock drift is corrected a frame at a time.** The sound card and the PC clock never
  agree exactly. Rather than letting the buffer run dry or overflow every few minutes
  (a click), airout drops or repeats a single frame now and then, at the spot where two
  neighbouring frames are most alike.
- **Timers that are actually on time.** Windows wakes sleeping threads on a 15.6 ms grid
  and, before Python 3.13, the asyncio clock ticks on the same grid - while audio packets
  have to leave every 8 ms. While streaming, airout switches the timer grid to 1 ms and
  runs the event loop on the high-resolution clock.
- **No background throttling.** Windows 11 slows down processes whose window is not in
  front ("efficiency mode"). A streamer runs in the background by design, so it opts out
  and raises its priority one notch.
- **Only the audio protocol is connected.** Remote-control and metadata channels are
  skipped.
- **A stereo pair is driven as two speakers.** Only Apple's own senders can address a
  HomePod pair as one stereo device; any other sender that connects to it gets sound
  from one of the two. So airout opens a stream to each speaker, sends the left channel
  to one and the right channel to the other, and keeps both on one timeline: each packet
  is filled with the audio that belongs at its position in time, whichever stream asks
  and whenever, so the two speakers are told to play the same instant at the same
  moment. One capture and one buffer feed both. If one speaker cannot be kept, the other
  carries on alone, and airout goes back to both once both can be reached (it looks after a
  minute, and less often each time that fails). (`--one-speaker` does that from the start: the pair is then reached
  through its leader, and if that one refuses, the other is tried.)
- **Nothing is polled faster than needed.** Volume and keys are checked ten times a
  second; the display is redrawn four times a second.

## Numbers

"Before" is the straightforward build: pyatv as it ships, a general-purpose resampler
(soxr, HQ), stock asyncio. "After" is airout as it is now. Everything was measured on one
machine (Ryzen 9 9900X3D, Windows 11, Python 3.12, 48 kHz output device, HomePod stereo
pair over Wi-Fi) in live runs of 20-60 seconds each, so treat the figures as indicative.

| What | Before | After |
| --- | --- | --- |
| Speaker-side buffer | 1500 ms, a constant in pyatv | 300 ms by default, 50-2000 selectable |
| Audio queued up while connecting, then played late all session | 67-168 ms median, 234 ms worst (3 runs) | none: buffer sits at 20-26 ms median, 44 ms worst (3 runs) |
| Resampler holds audio back | blocks of 17-20 ms (output every 19.3 ms median, 23.0 ms worst) | 0.7 ms filter delay (output every 10.0 ms median, 13.0 ms worst) |
| Lowest jitter-buffer level before a packet is taken (30 ms target; under 8 ms is a dropout) | 11.8 ms | 20.2 ms |
| Dropouts (underruns) | 1 in a 24 s run | 0 in runs of 45 s and 40 s |
| An 8 ms sleep in the event loop really takes | 15.5 ms mean (14.7-16.6) | 8.6 ms mean (8.0-10.4) |
| Clock the sender paces itself with | 15.6 ms steps | 0.0001 ms steps |
| **Delay, sum of the stages above plus 10 ms of capture** | **about 1.6-1.7 s** | **about 0.34 s** |

What it costs: 3-5 % of one core while streaming (about 0.2 % of that 24-thread CPU) and
90 MB of memory. The control window adds its drawing on top: 7.4 % of one core with the
window open, 4.7 % with it minimized (20 s each). The low-delay resampler takes 0.89 % of a core against 0.78 % for
soxr's whole capture path, so that change bought latency with a little CPU, not the
other way round.

What is not in the table: the end-to-end delay has not been measured acoustically (that
needs a microphone at the speaker), and 300 ms is a cautious default rather than the
floor - how low `--latency` can go depends on your Wi-Fi.

## Limits

- Devices that require pairing (Apple TV, or a HomePod set to "Only people sharing this
  home") are listed but cannot be streamed to yet. In the Home app, set
  *Speakers & TV access* to "Anyone on the same network".
- airout captures the default output device and follows it when the default changes
  (about a second of silence). With `--source`, it stays on the device you named.
- One speaker (or one stereo pair) at a time. No multi-room.
- How tightly the two speakers of a pair stay together depends on how well each of them
  tracks the PC's clock over Wi-Fi, and has not been measured acoustically. Both streams
  leave the PC within about a millisecond of each other; a speaker on a poor connection
  can still drift or drop out by itself, and a short LATENCY makes that more likely.
- airout patches five internals of pyatv 0.18 (all in `hooks.py`); the dependency is
  pinned for that reason.
- Not affiliated with Apple. AirPlay and HomePod are trademarks of Apple Inc.

## Development

```powershell
git clone https://github.com/Luodian/airout
cd airout
python -m venv .venv
.venv\Scripts\pip install -e . pytest
.venv\Scripts\pytest
.venv\Scripts\airout gui --demo   # the window, with no speaker or audio device needed
```

## License

MIT

---

## 中文说明

把 Windows 电脑播放的所有声音，通过 AirPlay 发到 HomePod / HomePod mini（包括立体声对）。
在命令行里运行，不需要安装虚拟声卡。

```powershell
pip install git+https://github.com/Luodian/airout

airout gui                       # 控制窗口：一个开关、几个调节条、示波器和日志
airout shortcut --startup        # 桌面/开始菜单快捷方式，并在登录 Windows 时自动启动
airout                           # 终端里的交互界面：方向键选音箱，回车开始
airout list                      # 列出局域网里的 AirPlay 音箱
airout stream "Living Room" --mute-local    # 直接开始，并把电脑自己的扬声器静音
```

控制窗口里：`ENGAGE / DISENGAGE`（或空格）开关推流；`VOLUME` 是 Windows 音量（音箱跟随它），
`CEILING` 是 Windows 音量 100 时对应的音箱音量，`LATENCY` / `BUFFER` 是音箱端和本机的缓冲
（修改后推流会重启约 1 秒）；`PC OUTPUT` 列出电脑自己的输出设备（耳机、显示器、音箱），带 `>` 的是
Windows 当前播放的设备，也就是送到 AirPlay 的声音来源，点击另一个（或按 `O`）即可切换，和任务栏的
声音菜单效果相同，正在进行的推流会在一两秒内跟过去；`MUTE THE PC OUTPUT WHILE AIRPLAY IS LIVE`
只在推流期间静音这个设备：勾上就只有 AirPlay 音箱出声，不勾则耳机或音箱同时出声；音箱掉线会一直自动重连，
期间电脑自己的声音会恢复。音箱列表下面的 `PAIR PLAYS LEFT + RIGHT`（或按 `P`）用于 HomePod 立体声对：
勾上时左声道送到其中一台、右声道送到另一台；不勾则只由其中一台播放全部声音。`SWAP L/R`（或按 `X`）
交换左右——立体声对不会告诉发送端哪一台是左边，试一次就知道了。同一时间只运行一个 airout：
再次打开会把已有的窗口调到前面，命令行里的 `airout stream` 则会提示已在运行并退出。
`airout shortcut --remove` 可删除快捷方式和开机启动。

终端里运行时的按键：`+` `-` 调音量，`[` `]` 把延迟调低 / 调高 50 毫秒，`g` 开关游戏模式，`m` 切换电脑静音，
`s` 停止并回到音箱列表，`q` 退出。

- **音量**：音箱音量跟随 Windows 系统音量。键盘音量键、任务栏音量条、静音键都直接作用在音箱上。
  为了防止突然很响，Windows 的 100 对应音箱的 50（用 `--max-volume` 修改）。
  想固定音箱音量，用 `--volume 0-100`。
- **延迟**：默认让音箱缓冲 300 毫秒（pyatv 原本是 1500 毫秒），本机另有约 35 毫秒。
  网络好可以用 `[` 往下调，直到声音开始断续，再调回一两档；调好的值会被记住。
- **游戏模式**：窗口或终端里按 `G`，或 `airout stream --game`。它有自己的一组设置：音箱端 50 毫秒、
  本机 25 毫秒，加上采集合计约 85 毫秒（默认设置约 340 毫秒）；关掉就回到平时听音乐的设置。
  电脑太忙而断音时（一分钟内第二次），本机缓冲自动加 10 毫秒，最多到 60，不用重启推流；
  网络持续丢包时，音箱端自动加 50 毫秒，最多到 200，推流会重启约 1 秒。自动调高的值不会保存，
  下次启动或重新开关游戏模式又从最短开始。音箱不会报告自己断音，所以如果听到断续而日志里没有提示，
  请按 `]` 手动调高。85 毫秒是各环节相加的结果，没有用麦克风实测；对反应要求极高的游戏，还是有线耳机更好。
  界面里的 packets resent 是音箱要求重发的包数，持续上涨说明延迟设得太低。
- **看视频**：延迟无法完全消除，请在播放器里设置音频延迟补偿来对齐画面。
- **立体声对**：只有苹果自己的设备能把一对 HomePod 当成一个立体声设备来推流，其他发送端连上去只有其中
  一台出声。所以 airout 给两台各开一路流，左声道给一台、右声道给另一台，并让两路流共用同一条时间线
  （同一时刻的声音在两台上被安排在同一时刻播放）。两台之间实际能对得多齐取决于各自的 Wi‑Fi，没有做声学实测；
  其中一台连不上时会先只用另一台，两台都能连上后自动恢复立体声（一分钟后开始检查）。命令行里用 `--one-speaker` 只用一台，`--swap` 交换左右。

### 优化前后对比

"优化前"指直接拼起来的版本（原版 pyatv + 通用重采样库 soxr + 标准 asyncio），"优化后"是现在的 airout。
数据来自同一台电脑上每次 20–60 秒的实际推流，仅供参考。

| 项目 | 优化前 | 优化后 |
| --- | --- | --- |
| 音箱端缓冲 | 1500 毫秒（pyatv 写死） | 默认 300 毫秒，50–2000 可调 |
| 建立连接期间积压、之后一直晚播的声音 | 中位数 67–168 毫秒，最差 234 毫秒 | 无积压：缓冲稳定在 20–26 毫秒 |
| 重采样器扣住的声音 | 每批 17–20 毫秒 | 滤波延迟 0.7 毫秒 |
| 取包前缓冲最低水位（目标 30 毫秒，低于 8 毫秒会断音） | 11.8 毫秒 | 20.2 毫秒 |
| 断音（欠载）次数 | 24 秒内 1 次 | 45 秒和 40 秒两次测试均为 0 |
| 事件循环里睡 8 毫秒实际耗时 | 平均 15.5 毫秒 | 平均 8.6 毫秒 |
| **各环节延迟合计（含 10 毫秒采集）** | **约 1.6–1.7 秒** | **约 0.34 秒** |

代价：推流时占单核 3–5%，内存 90 MB。端到端延迟是各环节相加得出的，没有做声学实测。
- **需要配对的设备**（Apple TV，或设置为"仅限共享此家庭的用户"的 HomePod）暂不支持。
  请在"家庭"App 里把"扬声器与电视"的访问权限设为"同一网络上的任何人"。
