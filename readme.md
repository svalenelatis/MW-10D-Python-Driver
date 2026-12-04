This is a lightweight Python driver for the MW-10D Variable Impedence Match device. 

It runs over serial and an RS422 connection. We will be controlling it with a custom-made driver in Python, that will run on a Raspberry Pi. For testing, we're using a spare arduino
with a loosely made copy of the device's communications.

Our focus is safety, and a layer of separation between user commands and device commands, with strong lockouts and an eventual password system.

We will make multiple versions of this driver, scoped to different folders. This allows us to reach workable checkpoints for the research team to continue development, but allow us to improve over time the usability and safety of the driver.

The scoping is as follows.

V0: The debugger. Sends a one-shot ACT readback request every 200 ms (configurable) and directly dumps the raw serial response. Defaults to /dev/ttyUSB0 at 9600 baud, 8-N-1.

V1: The super basic wrapper. Defaults to raw listening mode, sending ACT- and directly dumping serial output to the terminal. Polling mode sends one-shot ACT requests every 200 ms by default (configurable). Type t and press Enter to toggle modes.


V1.5: Tkinter status display with repeated one-shot ACT polling (50 ms by default) and raw serial output left visible in the terminal. The command field accepts `Toggle`, `C1 X`, and `C2 X`; every mode or capacitor write requires terminal y/n confirmation. Startup reads the current mode without changing it. Capacitor writes are enabled only in Manual Tune mode, and closing or losing the connection does not send an automatic mode change.


V2: Tkinter-based, stateful controller in `V2/`. The GUI displays the last confirmed state while polling and marks it possibly stale after the configured polling timeout; a device reboot clears cached state. Serial requests are serialized. ACT is requested after a configurable minimum pause following the previous ACT reply (0.2 seconds by default), RFV every 3 seconds, and RUT every second. Action requests take priority over routine polls. The response timeout defaults to 5 seconds, and failed links are retried with capped backoff.

The mode selector offers Manual Tune and Auto Tune. If the device reports Analog Remote, selecting either mode first asks for confirmation, sends `LOC`, verifies readback, and sends `TAM` only if needed. Manual capacitor controls are visually enabled according to the observed mode; command intents are queued and checked against fresh ACT state and a clear, recent RFV fault vector before sending. If state is stale, the controller requests fresh readbacks first. The bounded action queue prioritizes user actions over routine polls. Controls remain responsive while the serial link is busy; the configurable manual command lockout is enforced by the command scheduler. Manual controls support typed 0-99 positions and -10/-1/+1/+10 steps. V2 uses the V1.5-verified `SCO`/`SCT` decimal commands for these controls; the device manual separately documents `G01`/`G02` hexadecimal commands, so confirm the target device protocol before deployment.

Preset selection is separate from applying a preset. Apply asks for confirmation; Manual Tune uses `RCL n`, while Auto Tune uses `MOD n`. Manual Tune offers presets 0-9; Auto Tune offers 0-9 and A-B. Preset C is hidden by default because the manual says it is invalid in Automatic Control mode (DIP switch 12 ON); it can be enabled in Settings only when the hardware configuration is known. The dashboard shows C1/C2 positions first in live readback, followed by the remaining ACT fields, uptime, and fault-vector status. It also has a maintenance terminal and a 60-second graph of numeric readbacks; missing DC-bias samples leave gaps in the graph. The terminal uses smaller text and timestamps sent commands. The maintenance terminal rejects continuous commands (trailing `-`) so they cannot occupy the serialized polling link indefinitely.

Mode and preset controls are centered in a prominent control panel above Live Readback; Settings remains in the upper-right of the header. Settings allow changing polling intervals, the serial response timeout, ACT freshness and polling timeout values, the manual command lockout, enabling Preset C, and switching among Light, Dark, and Blue color themes. Command response durations are shown in the maintenance terminal for hardware timing diagnostics. Blue uses midnight-blue surfaces with electric-blue highlights and a light-gray graph. Password authentication is deferred; V2 implements state and fault checks but does not yet provide password protection. Closing the GUI does not send an automatic mode change. The maintenance terminal displays a persistent warning because raw commands bypass GUI safety checks. A confirmation is shown once per application session; after any maintenance command, cached device state is cleared and read back again.

To run on the Raspberry Pi, install `V2/requirements.txt` and launch `V2/main.py`. The default port is `/dev/ttyUSB0`; `--port`, `--baudrate`, `--poll-interval`, `--response-timeout`, `--rut-interval`, `--rfv-interval`, and `--retry-delays` can be used to configure the connection and polling behavior. Install the OS Tkinter package if it is not already available.





V3: Controller is built into a custom housing, with GPIO pins used for physical buttons. Rotary encoders/potentiomters are used for when, and only when, manual tuning mode is safe by state and explictly allowed. All actions are double checked when submitted. Include a auto-tune safety lockout where needed. 


Resources:

We're working with an MW-10D Variable Impedence Match, with a controller box. The controller box has a remote interface 24 pin connector, configured for RS422. We will be controlling it via serial and ASCII with a Raspberry Pi.

In the repository, - 1015-001.pdf is the instruction manual provided. Review when deciding between best practices for the official documentation.

