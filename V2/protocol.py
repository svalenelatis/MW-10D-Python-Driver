import re
from dataclasses import dataclass
from typing import Optional, Tuple


MODE_NAMES = {
    "1": "Manual Tune",
    "2": "Analog Remote",
    "3": "Auto Tune",
}
PRESET_VALUES = set("0123456789ABC")
NUMERIC_PATTERN = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
HEX_PATTERN = re.compile(r"[0-9A-Fa-f]{4}")
RUT_PATTERN = re.compile(r"(\d+)\.(\d{2})\.(\d{2})")


@dataclass(frozen=True)
class ActStatus:
    rdc: Optional[float]
    rpp: Optional[float]
    c1: Optional[int]
    c2: Optional[int]
    mode: Optional[str]
    preset: Optional[str]
    rps: str


FAULT_BITS = {
    14: "Controller hardware fault",
    13: "Code ROM fault",
    12: "External RAM fault",
    11: "Internal RAM fault",
}


def _response_body(response: bytes, command: str) -> bytes:
    command_bytes = command.encode("ascii")
    echo_index = response.find(command_bytes)
    body = response[echo_index + len(command_bytes) :] if echo_index >= 0 else response
    body = body.lstrip(b"\r\n")
    body = body.rstrip(b"\r\n")
    if body.endswith(b"*"):
        body = body[:-1].rstrip(b"\r\n")
    return body


def _number(field: bytes) -> Optional[float]:
    text = field.decode("ascii").strip()
    if not text or not NUMERIC_PATTERN.fullmatch(text):
        return None
    return float(text)


def _position(field: bytes) -> Optional[int]:
    text = field.decode("ascii").strip()
    if not text.isdecimal():
        return None
    value = int(text, 10)
    return value if 0 <= value <= 99 else None


def parse_act_payload(payload: bytes) -> Optional[ActStatus]:
    try:
        payload.decode("ascii")
    except UnicodeDecodeError:
        return None

    fields = None
    if len(payload) == 22:
        fields = (
            payload[0:5],
            payload[5:10],
            payload[10:15],
            payload[15:20],
            payload[20:22],
        )
    else:
        tokens = payload.replace(b"\r", b" ").replace(b"\n", b" ").split()
        if len(tokens) == 4 and len(tokens[3]) == 4:
            fields = (tokens[0], tokens[1], tokens[2], tokens[3][:2], tokens[3][2:])

    if fields is None:
        return None

    rdc, rpp, c1, c2, rps = fields
    rps_text = rps.decode("ascii").strip().upper()
    if len(rps_text) != 2 or rps_text[0] not in MODE_NAMES or rps_text[1] not in PRESET_VALUES:
        return None

    return ActStatus(
        rdc=_number(rdc),
        rpp=_number(rpp),
        c1=_position(c1),
        c2=_position(c2),
        mode=MODE_NAMES[rps_text[0]],
        preset=rps_text[1],
        rps=rps_text,
    )


def extract_act_status(response: bytes) -> Optional[ActStatus]:
    return parse_act_payload(_response_body(response, "ACT"))


def parse_fault_vector(response: bytes) -> Optional[int]:
    body = _response_body(response, "RFV").decode("ascii", errors="ignore")
    match = HEX_PATTERN.search(body)
    return int(match.group(0), 16) if match else None


def describe_fault_vector(vector: int) -> Tuple[str, ...]:
    faults = [
        description
        for bit, description in FAULT_BITS.items()
        if vector & (1 << bit)
    ]
    unknown_bits = vector & ~sum(1 << bit for bit in FAULT_BITS)
    if unknown_bits:
        faults.append(f"Unassigned fault-vector bits set (0x{unknown_bits:04X})")
    return tuple(faults)


def parse_uptime(response: bytes) -> Optional[str]:
    body = _response_body(response, "RUT=")
    if not body:
        body = _response_body(response, "RUT")
    match = RUT_PATTERN.search(body.decode("ascii", errors="ignore"))
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    return f"{int(hours):02d}:{minutes}:{seconds}"


def capacitor_command(channel: str, position: int) -> str:
    if channel not in ("C1", "C2"):
        raise ValueError("Channel must be C1 or C2.")
    if isinstance(position, bool) or not isinstance(position, int) or not 0 <= position <= 99:
        raise ValueError("Capacitor position must be an integer from 0 to 99.")
    return ("SCO " if channel == "C1" else "SCT ") + str(position)


def preset_command(mode: str, preset: str) -> str:
    preset = preset.upper()
    if preset not in PRESET_VALUES:
        raise ValueError("Preset must be 0-9 or A-C.")
    if mode == "Manual Tune":
        if preset not in "0123456789":
            raise ValueError("Manual Tune supports presets 0-9 only.")
        return f"RCL {preset}"
    if mode == "Auto Tune":
        return f"MOD {preset}"
    raise ValueError("Presets are unavailable in the current mode.")


def store_preset_command(preset: str) -> str:
    preset = preset.upper()
    if preset not in "0123456789":
        raise ValueError("Manual Tune preset storage supports locations 0-9 only.")
    return f"STO {preset}"


def validate_maintenance_command(text: str) -> str:
    command = text.strip()
    if not command:
        raise ValueError("Enter a command.")
    if len(command) > 16:
        raise ValueError("Commands must be 16 characters or fewer.")
    if command.endswith("-"):
        raise ValueError(
            "Continuous commands are disabled in the polling terminal; use one-shot commands."
        )
    try:
        command.encode("ascii")
    except UnicodeEncodeError as error:
        raise ValueError("Commands must contain ASCII characters only.") from error
    if any(ord(character) < 0x20 or ord(character) > 0x7E for character in command):
        raise ValueError("Commands cannot contain control characters.")
    return command
