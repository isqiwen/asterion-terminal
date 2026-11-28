"""Give the packaged Terminal its own Mach-O build UUID before code signing."""
from pathlib import Path
import struct
import subprocess
import sys
import uuid


def build_uuid(program):
    line, = subprocess.check_output(["dwarfdump", "--uuid", program], text=True).splitlines()
    label, value, architecture, _ = line.split(maxsplit=3)
    if (label, architecture) != ("UUID:", "(arm64)"):
        raise ValueError(f"Expected an arm64 executable: {program}")
    return uuid.UUID(value)


def assign_uuid(program, electron, bundle_id):
    original = build_uuid(electron)
    branded = uuid.uuid5(original, bundle_id)
    # LC_UUID contains its command, byte length, and the 16-byte UUID.
    header = struct.pack("<II", 0x1b, 24)
    command = header + original.bytes
    image = program.read_bytes()
    if image.count(command) != 1:
        raise ValueError(f"Expected the original Electron LC_UUID in {program}")
    program.write_bytes(image.replace(command, header + branded.bytes))
    if build_uuid(program) != branded:
        raise ValueError(f"Packaged Terminal has the wrong build UUID: {program}")


if __name__ == "__main__":
    assign_uuid(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
