import struct

IPV4 = 0x0800
IPV6 = 0x86DD
VLAN_TAGS = frozenset((0x8100, 0x88A8))
TCP = 6
UDP = 17
HIP = 139
FRAGMENT = 44
AUTHENTICATION = 51
EXTENSIONS = frozenset((0, 43, 60, 135, 140))

SHARED_PORTS = frozenset((
    11, 22, 23, 26, 38, 39, 53, 56, 57, 59, 66, *range(69, 75), 76, 77, 79, 89, 93, 98, 101, 107, 115, 118,
    144, 145, 150, 217, 389, 513, 514, 1029, *range(1540, 1543), 1545, 1550, *range(1560, 1592), 2483, 2484,
    *range(2701, 2705), 3268, 3269, 3306, 3307, 3389, 5432, 5900,
))
TCP_PORTS = SHARED_PORTS | {
    20, 21, 135, 139, 445, 512, 636, 1433, 1521, 2393, 2394, 2725, 2869, 3868, 3869, 5500, 5722, 5800, 9389,
}
UDP_PORTS = SHARED_PORTS | {67, 137, 138, 500, 1028, 1434, 1900, 2535, 3702, 54915}
BLOCKED_PORTS = {TCP: TCP_PORTS, UDP: UDP_PORTS}

U16 = struct.Struct(">H")
IPV4_HEADER = struct.Struct(">BxHxxHxB")
IPV6_HEADER = struct.Struct(">BxxxHB")


def port_allowed(frame, protocol, position, end):
    ports = BLOCKED_PORTS.get(protocol)
    if ports is None:
        return True
    return position + 4 <= end and U16.unpack_from(frame, position + 2)[0] not in ports


def ipv4_allowed(frame, start):
    if len(frame) < start + 20:
        return False
    version, length, fragment, protocol = IPV4_HEADER.unpack_from(frame, start)
    header = (version & 15) * 4
    if version >> 4 != 4 or header < 20 or length < header or start + length > len(frame):
        return False
    if fragment & 0x1FFF:
        return True
    return port_allowed(frame, protocol, start + header, start + length)


def ipv6_allowed(frame, start):
    position = start + 40
    if len(frame) < position:
        return False
    version, length, protocol = IPV6_HEADER.unpack_from(frame, start)
    end = position + length
    if version >> 4 != 6 or end > len(frame):
        return False
    while True:
        if protocol == FRAGMENT:
            if position + 8 > end:
                return False
            if U16.unpack_from(frame, position + 2)[0] & 0xFFF8:
                return True
            size = 8
        elif protocol in EXTENSIONS or protocol == AUTHENTICATION:
            if position + 2 > end:
                return False
            size = (frame[position + 1] + 2) * 4 if protocol == AUTHENTICATION else (frame[position + 1] + 1) * 8
            if position + size > end:
                return False
        else:
            return protocol != HIP and port_allowed(frame, protocol, position, end)
        protocol = frame[position]
        position += size


def frame_allowed(frame):
    size = len(frame)
    if size < 14:
        return False
    position = 12
    kind = U16.unpack_from(frame, position)[0]
    while kind in VLAN_TAGS:
        position += 4
        if size < position + 2:
            return False
        kind = U16.unpack_from(frame, position)[0]
    if kind == IPV4:
        return ipv4_allowed(frame, position + 2)
    if kind == IPV6:
        return ipv6_allowed(frame, position + 2)
    return True
