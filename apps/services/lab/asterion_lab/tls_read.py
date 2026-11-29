"""Pinned mutual TLS and length-prefixed frames used by service readers."""
import hashlib
import socket
import ssl
import struct


def connect(origin, service):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # The paired certificate fingerprint is the trust anchor.
    context.load_cert_chain(origin["certificate_file"], origin["private_key_file"])
    with socket.create_connection((origin["host"], origin["port"]), timeout=10) as connection:
        stream = context.wrap_socket(connection)
    if hashlib.sha256(stream.getpeercert(binary_form=True)).hexdigest() != origin["fingerprint"]:
        stream.close()
        raise ssl.SSLError(f"{service} certificate does not match its configured fingerprint")
    stream.settimeout(60)
    return stream


def read_frame(stream, payload, limit, service):
    def receive(size):
        data = bytearray()
        while len(data) < size:
            chunk = stream.recv(size - len(data))
            if not chunk:
                raise ConnectionError(f"{service} closed the connection")
            data.extend(chunk)
        return bytes(data)

    stream.sendall(struct.pack("!I", len(payload)) + payload)
    size, = struct.unpack("!I", receive(4))
    if not 0 < size <= limit:
        raise ValueError(f"invalid {service} response size")
    return receive(size)
