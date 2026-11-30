import asyncio
import ctypes
import hashlib
import hmac
from ipaddress import ip_address
import secrets
import socket
import struct

from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .codec import ProtocolError

MAX_FRAME = 4 << 20
RSA_MODULUS = int(
    "e5a22d757626a24793eccf9574b33e3c8a77c2fd468a44ab335095be04336584"
    "d9f47a9728f07478b161d3a004fca4fd36da5f28d436c51bcd0baa515909fc2a"
    "3697941554747892e205cc165e53d7758175738a4350f22583b2f415aabe3810"
    "b5fc60d3958c257523355152c0fca6b6167864514af08b0a0017c76d69d54dff"
    "12b63cd7b3d83da7d13315dad870e6f4813a0c58a4d0a7e4d783a4dc2d3b3fa7"
    "1528549a71c415e02428cf75626d1ef8a7bc654d44efbc249bd5e3ac1dbbba0d", 16
)
PRIME_BYTES = bytes.fromhex(
    "e634471e75f2d76a0a3f5e252c5a6efb48edad645d31d9ecbc400416e14f5c6c"
    "2ed378602d6eb8e9478b99e6474932393538b4be7177e0e05d3aaed17b5ae87a"
    "a20f3dad37af019518f45b6dde76b2bfdfb140f379cc15383b304b7975b90796"
    "7553cd6fdaf08d68832b603120430a501067d21beb2ce2275a20036a2dc80f1c"
    "9d3ab9221afd5baceda5c2a31077c54fc6f274aaeba17ddd0b5c68f4f8e751a8"
    "90a58648147a82e6f4f532ccdc939a12942799a713500e17dd4f6ff216cd54c7"
)
PRIME = int.from_bytes(PRIME_BYTES)
GENERATOR = 5
UINT64 = (1 << 64) - 1


def sha1(data):
    return hashlib.sha1(data).digest()


def integer_bytes(value):
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8))


MULTIPLIER = int.from_bytes(sha1(PRIME_BYTES + b"\0" * 191 + b"\5"))
GROUP_PROOF = bytes(left ^ right for left, right in zip(sha1(PRIME_BYTES), sha1(b"\5"), strict=True))


def md4(data):
    output = ctypes.create_string_buffer(16)
    if not _md4(data, len(data), output):
        raise ProtocolError("Could not compute the VPN checksum")
    return output.raw


_md4 = ctypes.CDLL("libcrypto.so.3").MD4
_md4.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p)
_md4.restype = ctypes.c_void_p


def checksum(data):
    aligned = data + b"\0" * (-len(data) % 8)
    value = sum(word for (word,) in struct.iter_unpack("<Q", aligned)) & UINT64
    digest = md4(struct.pack("<Q", value))
    return bytes((first + second) & 0xff for first, second in zip(digest[:8], digest[8:], strict=True))


class RecordCipher:
    def __init__(self, key):
        self.tx_iv = bytes(16)
        self.rx_iv = bytes(16)
        self.rekey(key)

    def rekey(self, key):
        if len(key) != 32:
            raise ProtocolError("Invalid VPN key size")
        self.key = algorithms.AES(key)

    def encrypt(self, payload):
        if not 0 < len(payload) <= MAX_FRAME - 24:
            raise ProtocolError("Invalid VPN message length")
        pad = -(len(payload) + 9) % 16
        body = payload + b"\xcc" * pad
        encryptor = Cipher(self.key, modes.CBC(self.tx_iv)).encryptor()
        result = encryptor.update(body + checksum(body) + bytes([pad + 9])) + encryptor.finalize()
        self.tx_iv = result[-16:]
        return result

    def decrypt(self, ciphertext):
        if not ciphertext or len(ciphertext) > MAX_FRAME or len(ciphertext) % 16:
            raise ProtocolError("Invalid encrypted message length")
        decryptor = Cipher(self.key, modes.CBC(self.rx_iv)).decryptor()
        self.rx_iv = ciphertext[-16:]
        plain = decryptor.update(ciphertext) + decryptor.finalize()
        pad = plain[-1]
        if not 9 <= pad <= 24 or pad >= len(plain):
            raise ProtocolError("Invalid VPN message trailer")
        if not hmac.compare_digest(checksum(plain[:-9]), plain[-9:-1]):
            raise ProtocolError("VPN message checksum mismatch")
        return plain[:-pad]


class Channel:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.cipher = None
        self.send_lock = asyncio.Lock()

    @classmethod
    async def open(cls, host, port):
        family = socket.AF_INET6 if ip_address(host).version == 6 else socket.AF_INET
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, family=family), 10)
        return cls(reader, writer)

    async def read_raw(self, size):
        try:
            return await self.reader.readexactly(size)
        except asyncio.IncompleteReadError as error:
            raise ProtocolError("The peer closed the VPN connection") from error

    async def write_raw(self, payload):
        self.writer.write(payload)
        await asyncio.wait_for(self.writer.drain(), 15)

    async def send(self, payload):
        async with self.send_lock:
            if self.cipher:
                payload = self.cipher.encrypt(payload)
            if not 0 < len(payload) <= MAX_FRAME:
                raise ProtocolError("Invalid VPN message length")
            await self.write_raw(struct.pack(">I", len(payload)) + payload)

    async def receive(self, maximum=MAX_FRAME):
        size = struct.unpack(">I", await self.read_raw(4))[0]
        if not 0 < size <= maximum:
            raise ProtocolError("The VPN record exceeds the size limit")
        payload = await self.read_raw(size)
        return self.cipher.decrypt(payload) if self.cipher else payload

    def use_key(self, key):
        if self.cipher:
            self.cipher.rekey(key[:32])
        else:
            self.cipher = RecordCipher(key[:32])

    async def close(self):
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), 2)
        except OSError:
            pass


async def open_control_channel(host, port, purpose, rid, credential, modulus=RSA_MODULUS):
    channel = await Channel.open(host, port)
    try:
        secret = secrets.token_bytes(64)
        marker = struct.pack("<I", 3)
        public = rsa.RSAPublicNumbers(65537, modulus).public_key()
        encrypted = public.encrypt(struct.pack("<III", 3, 0x4b, purpose) + secret, padding.PKCS1v15())
        await channel.send(marker)
        await channel.send(encrypted)
        if await channel.receive() != marker:
            raise ProtocolError("The server did not confirm the VPN protocol version")
        channel.use_key(secret)
        key = await authenticate(channel, rid, credential)
        channel.use_key(key)
        return channel
    except BaseException:
        await channel.close()
        raise


def sh_message(state, *records):
    values = ((0x10000000, struct.pack(">I", state)), *records)
    return b"".join(struct.pack(">I", kind | len(value)) + value for kind, value in values)


def sh_fields(payload, expected_state, *expected_kinds):
    view = memoryview(payload)
    items = []
    while len(view):
        if len(view) < 4:
            raise ProtocolError("Incomplete VPN authentication message")
        header = struct.unpack_from(">I", view)[0]
        size = header & 0x07ffffff
        if not 0 < size <= 0x2800 or len(view) < size + 4:
            raise ProtocolError("Invalid VPN authentication field length")
        items.append((header & 0xf8000000, view[4:4 + size].tobytes()))
        view = view[4 + size:]
    if items == [(0x10000000, bytes(4))]:
        raise ProtocolError("The server rejected the VPN password")
    if not items or items[0] != (0x10000000, struct.pack(">I", expected_state)):
        raise ProtocolError("Unexpected VPN authentication step")
    if tuple(tag for tag, _ in items[1:]) != expected_kinds:
        raise ProtocolError("Invalid VPN authentication fields")
    return tuple(value for _, value in items[1:])


def identity_bytes(rid):
    return struct.pack(">4H", *(rid >> shift & 0xFFFF for shift in (0, 16, 32, 48)))


def password_hash(rid, password, salt):
    return int.from_bytes(sha1(salt + sha1(identity_bytes(rid) + b":" + password)))


def verifier(rid, password, salt):
    return pow(GENERATOR, password_hash(rid, password, salt), PRIME)


def public_share(value):
    share = int.from_bytes(value)
    if not 1 <= share < PRIME or len(value) > 192:
        raise ProtocolError("Invalid VPN authentication public value")
    return share


def scramble(a, b):
    return int.from_bytes(sha1(a.rjust(192, b"\0") + b.rjust(192, b"\0")))


def proofs(rid, salt, a, b, shared):
    value = integer_bytes(shared)
    key = sha1(value + b"\0\0\0\0") + sha1(value + b"\0\0\0\1")
    first = sha1(GROUP_PROOF + sha1(identity_bytes(rid)) + salt + a + b + key)
    return key, first, sha1(a + first + key)


class Initiator:
    def __init__(self, rid, password):
        self.rid = rid
        self.password = password
        self.exponent = int.from_bytes(secrets.token_bytes(32)) + 1536
        self.a = integer_bytes(pow(GENERATOR, self.exponent, PRIME))
        self.salt = None
        self.key = None
        self.server_proof = None

    def hello(self):
        return sh_message(1, (0x20000000, struct.pack("<Q", self.rid)))

    def challenge(self, response):
        prime, generator, self.salt = sh_fields(response, 2, 0x30000000, 0x40000000, 0x50000000)
        if prime != PRIME_BYTES or generator != b"\5":
            raise ProtocolError("Unknown VPN server cryptographic group")
        return sh_message(3, (0x60000000, self.a))

    def proof(self, response):
        (b,) = sh_fields(response, 4, 0x60000000)
        x = password_hash(self.rid, self.password, self.salt)
        base = (public_share(b) - MULTIPLIER * pow(GENERATOR, x, PRIME)) % PRIME
        if not base:
            raise ProtocolError("Invalid VPN shared key")
        shared = pow(base, self.exponent + scramble(self.a, b) * x, PRIME)
        self.key, client_proof, self.server_proof = proofs(self.rid, self.salt, self.a, b, shared)
        return sh_message(5, (0x70000000, client_proof))

    def confirm(self, response):
        (proof,) = sh_fields(response, 6, 0x70000000)
        if not hmac.compare_digest(proof, self.server_proof):
            raise ProtocolError("Could not authenticate the VPN peer")
        return self.key


async def authenticate(channel, rid, password):
    exchange = Initiator(rid, password)
    await channel.send(exchange.hello())
    await channel.send(exchange.challenge(await channel.receive()))
    await channel.send(exchange.proof(await channel.receive()))
    return exchange.confirm(await channel.receive())


async def respond(channel, rid, password):
    (hello,) = sh_fields(await channel.receive(), 1, 0x20000000)
    if hello != struct.pack("<Q", rid):
        raise ProtocolError("The VPN peer supplied a different ID")
    salt = secrets.token_bytes(16)
    await channel.send(sh_message(2, (0x30000000, PRIME_BYTES), (0x40000000, b"\5"), (0x50000000, salt)))
    (a,) = sh_fields(await channel.receive(), 3, 0x60000000)
    client_share = public_share(a)
    derived = verifier(rid, password, salt)
    exponent = int.from_bytes(secrets.token_bytes(32)) + 1536
    b = integer_bytes((MULTIPLIER * derived + pow(GENERATOR, exponent, PRIME)) % PRIME)
    await channel.send(sh_message(4, (0x60000000, b)))
    shared = pow(client_share * pow(derived, scramble(a, b), PRIME) % PRIME, exponent, PRIME)
    key, client_proof, server_proof = proofs(rid, salt, a, b, shared)
    (received,) = sh_fields(await channel.receive(), 5, 0x70000000)
    if not hmac.compare_digest(client_proof, received):
        raise ProtocolError("Could not verify the VPN peer password")
    await channel.send(sh_message(6, (0x70000000, server_proof)))
    return key
