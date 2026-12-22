"""The ssh-agent protocol and the disk passphrase derived from the 1Password key."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import socket
import struct
from typing import List, Sequence, Tuple

from . import proc, state, ui
from .config import (
    FILE_MODE_PRIVATE,
    LUKS_KEY_ITEM,
    NO_KEY_NOTICE,
)
from .ui import YoError


# Changing LUKS_SIGN_DATA or LUKS_KDF_INFO changes every existing disk's passphrase.
LUKS_SIGN_DATA = b"yolobox luks v1"
LUKS_KDF_INFO = b"yolobox luks passphrase v1"
# Title of the 1Password item whose public key is the operator's login to a box.
OPERATOR_KEY_ITEM = "yolobox-operator"
AGENT_CONNECT_TIMEOUT = 10
# A sign request waits for the human to approve 1Password's prompt.
AGENT_REPLY_TIMEOUT = 300
AGENT_MAX_REPLY_BYTES = 1 << 20
ED25519_SIGNATURE_LENGTH = 64
# Message types of draft-miller-ssh-agent.
SSH_AGENT_FAILURE = 5
SSH_AGENT_REQUEST_IDENTITIES = 11
SSH_AGENT_IDENTITIES_ANSWER = 12
SSH_AGENT_SIGN_REQUEST = 13
SSH_AGENT_SIGN_RESPONSE = 14


def ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def read_count(buf: bytes, pos: int) -> Tuple[int, int]:
    if pos + 4 > len(buf):
        raise YoError("the ssh agent sent a truncated message")
    return struct.unpack_from(">I", buf, pos)[0], pos + 4


def read_ssh_string(buf: bytes, pos: int) -> Tuple[bytes, int]:
    length, start = read_count(buf, pos)
    if start + length > len(buf):
        raise YoError("the ssh agent sent a truncated message")
    return buf[start : start + length], start + length


def parse_agent_identities(body: bytes) -> List[Tuple[bytes, str]]:
    count, pos = read_count(body, 0)
    identities = []
    for _ in range(count):
        blob, pos = read_ssh_string(body, pos)
        comment, pos = read_ssh_string(body, pos)
        identities.append((blob, comment.decode("utf-8", "replace")))
    return identities


def parse_agent_signature(body: bytes) -> bytes:
    signature, _ = read_ssh_string(body, 0)
    algorithm, pos = read_ssh_string(signature, 0)
    raw, _ = read_ssh_string(signature, pos)
    if algorithm != b"ssh-ed25519":
        raise YoError(
            f"the {LUKS_KEY_ITEM} key signed with "
            f"{algorithm.decode('utf-8', 'replace')}; it must be an Ed25519 key"
        )
    if len(raw) != ED25519_SIGNATURE_LENGTH:
        raise YoError(
            f"the ssh agent returned a {len(raw)}-byte Ed25519 signature, not "
            f"{ED25519_SIGNATURE_LENGTH}"
        )
    return raw


def key_type(blob: bytes) -> str:
    kind, _ = read_ssh_string(blob, 0)
    return kind.decode("utf-8", "replace")


def derive_luks_passphrase(raw_signature: bytes) -> bytes:
    return (
        hmac.new(raw_signature, LUKS_KDF_INFO, hashlib.sha256)
        .hexdigest()
        .encode("ascii")
    )


def unique_key_titled(identities: Sequence[Tuple[bytes, str]], title: str) -> bytes:
    """The one agent key whose comment is `title`; none or several is an error."""
    blobs = [blob for blob, comment in identities if comment == title]
    if not blobs:
        raise YoError(
            f"1Password's ssh agent has no key titled {title} — create an SSH Key "
            "item (Ed25519) with exactly that title in 1Password"
        )
    if len(blobs) > 1:
        raise YoError(
            f"1Password's ssh agent offers {len(blobs)} keys titled {title} — keep "
            "exactly one"
        )
    return blobs[0]


def write_operator_pub(sock_path: str) -> str:
    """Write the operator's public key, the ssh config's identity file, into the
    instance directory and return its line."""
    identities = ssh_agent_identities(sock_path)
    # No key at all is how a locked or half-started 1Password may look.
    if not identities:
        raise YoError(
            f"{NO_KEY_NOTICE} (the agent at {sock_path}; its {OPERATOR_KEY_ITEM} key "
            "logs in to the box)"
        )
    blob = unique_key_titled(identities, OPERATOR_KEY_ITEM)
    line = (
        f"{key_type(blob)} {base64.b64encode(blob).decode('ascii')} {OPERATOR_KEY_ITEM}"
    )
    path = state.in_instance(state.OPERATOR_PUB)
    if proc.read_text_file(path) != line + "\n":
        proc.private_dir(state.instance_dir())
        # 0600 though public: with the agent gone ssh reads it as a private key,
        # and any other mode draws a warning that misnames the failure.
        proc.atomic_write(path, line + "\n", FILE_MODE_PRIVATE)
    return line


def recv_exact(conn: socket.socket, count: int) -> bytes:
    chunks = []
    while count > 0:
        chunk = conn.recv(count)
        if not chunk:
            raise ConnectionResetError("connection closed mid-message")
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def read_agent_reply(conn: socket.socket) -> bytes:
    (length,) = struct.unpack(">I", recv_exact(conn, 4))
    if length == 0 or length > AGENT_MAX_REPLY_BYTES:
        raise YoError(
            f"the ssh agent announced a reply of {length} bytes, which no agent "
            "message has"
        )
    return recv_exact(conn, length)


REAPPROVE_HINT = "approve the prompt in 1Password and run the same yo command again"


def ssh_agent_call(sock_path: str, payload: bytes) -> bytes:
    """One request and its reply."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(AGENT_CONNECT_TIMEOUT)
            conn.connect(sock_path)
            try:
                conn.sendall(ssh_string(payload))
                conn.settimeout(AGENT_REPLY_TIMEOUT)
                return read_agent_reply(conn)
            except socket.timeout:
                raise YoError(
                    f"1Password's SSH agent at {sock_path} did not answer within "
                    f"{AGENT_REPLY_TIMEOUT} s — approve its prompt"
                )
            except (ConnectionResetError, BrokenPipeError) as failure:
                raise YoError(
                    f"1Password's SSH agent at {sock_path} hung up before it answered "
                    f"({failure}): its prompt was probably declined or timed out; "
                    f"{REAPPROVE_HINT}"
                )
    except (FileNotFoundError, ConnectionRefusedError) as failure:
        raise YoError(
            "1Password is not running on this host: nothing serves its SSH agent at "
            f"{sock_path} ({ui.os_error_reason(failure)}) — start 1Password with its "
            "SSH agent turned on, then run the command again"
        )
    except OSError as failure:
        raise YoError(
            f"1Password's SSH agent at {sock_path} is not answering: {failure}"
        )


def ssh_agent_identities(sock_path: str) -> List[Tuple[bytes, str]]:
    reply = ssh_agent_call(sock_path, bytes([SSH_AGENT_REQUEST_IDENTITIES]))
    if reply[0] != SSH_AGENT_IDENTITIES_ANSWER:
        raise YoError(
            f"the ssh agent answered message type {reply[0]} to a key listing"
        )
    return parse_agent_identities(reply[1:])


def ssh_agent_sign(sock_path: str, blob: bytes, data: bytes) -> bytes:
    request = bytes([SSH_AGENT_SIGN_REQUEST]) + ssh_string(blob) + ssh_string(data)
    reply = ssh_agent_call(sock_path, request + b"\0\0\0\0")
    if reply[0] == SSH_AGENT_FAILURE:
        raise YoError(
            f"1Password declined to sign with the {LUKS_KEY_ITEM} key — "
            f"{REAPPROVE_HINT}"
        )
    if reply[0] != SSH_AGENT_SIGN_RESPONSE:
        raise YoError(
            f"the ssh agent answered message type {reply[0]} to a sign request"
        )
    return parse_agent_signature(reply[1:])


class PassphraseSource:
    """The disk passphrase, derived when first needed and kept for the command. The
    block's end zeroes it: a bytearray, since bytes would stay until reused."""

    def __init__(self) -> None:
        self.derived = bytearray()

    def __enter__(self) -> PassphraseSource:
        return self

    def __exit__(self, *failure: object) -> None:
        self.derived[:] = bytes(len(self.derived))

    def __call__(self) -> bytearray:
        if not self.derived:
            self.derived += luks_passphrase()
        return self.derived

    def require_key(self) -> None:
        """Refuse unless the key is listed. No signature, so nothing prompts."""
        if not self.derived:
            luks_key(state.driver().op_sock())


def luks_key(sock_path: str) -> bytes:
    """The LUKS_KEY_ITEM key's blob, as 1Password's agent lists it."""
    blob = unique_key_titled(ssh_agent_identities(sock_path), LUKS_KEY_ITEM)
    if key_type(blob) != "ssh-ed25519":
        raise YoError(
            f"the {LUKS_KEY_ITEM} item in 1Password must be an Ed25519 key, not "
            f"{key_type(blob)}"
        )
    return blob


def luks_passphrase() -> bytes:
    sock_path = state.driver().op_sock()
    blob = luks_key(sock_path)
    ui.err(
        f"yo: 1Password: approve the {LUKS_KEY_ITEM} key (Touch ID); it derives "
        f"{state.box.name}'s disk passphrase"
    )
    signature = ssh_agent_sign(sock_path, blob, LUKS_SIGN_DATA)
    # The signature becomes the disk's only key. An agent that does not sign the same
    # bytes twice would lock the disk for ever, so prove it before one depends on it.
    if not os.path.exists(state.in_instance(state.ENCRYPTED)):
        if ssh_agent_sign(sock_path, blob, LUKS_SIGN_DATA) != signature:
            raise YoError(
                "the ssh agent signed the same data twice with different results, so "
                f"the {LUKS_KEY_ITEM} key's signature is not stable and the disk "
                "passphrase derived from it would be lost; the disk is not touched"
            )
    return derive_luks_passphrase(signature)
