"""mDNS packet parsing and protocol-specific decoders.

The relay only needs to forward mDNS packets, but having a small parser here
is useful when diagnosing discovery across routed networks.  The parser is
deliberately independent from the relay so that new protocol decoders can be
added without changing packet forwarding.
"""

import ipaddress
import json
import struct
from dataclasses import dataclass


RECORD_TYPE_NAMES = {
    1: "A",
    2: "NS",
    5: "CNAME",
    6: "SOA",
    12: "PTR",
    16: "TXT",
    28: "AAAA",
    33: "SRV",
    41: "OPT",
    47: "NSEC",
    255: "ANY",
}

CLASS_NAMES = {1: "IN"}


def record_type_name(rrtype):
    return RECORD_TYPE_NAMES.get(rrtype, "TYPE%d" % rrtype)


def class_name(rrclass, question=False):
    class_value = rrclass & 0x7fff
    name = CLASS_NAMES.get(class_value, "CLASS%d" % class_value)
    if question:
        marker = "QU" if rrclass & 0x8000 else "QM"
    else:
        marker = "FLUSH" if rrclass & 0x8000 else "CACHE"
    return "%s/%s" % (name, marker)


@dataclass(frozen=True)
class MdnsQuestion:
    name: str
    rrtype: int
    rrclass: int

    @property
    def type_name(self):
        return record_type_name(self.rrtype)

    @property
    def class_name(self):
        return class_name(self.rrclass, question=True)


@dataclass(frozen=True)
class MdnsResourceRecord:
    name: str
    rrtype: int
    rrclass: int
    ttl: int
    rdata: object
    raw_rdata: bytes
    section: str

    @property
    def type_name(self):
        return record_type_name(self.rrtype)

    @property
    def class_name(self):
        return class_name(self.rrclass)


@dataclass(frozen=True)
class MdnsPacket:
    identifier: int
    flags: int
    questions: tuple
    answers: tuple
    authorities: tuple
    additionals: tuple

    @property
    def records(self):
        return self.answers + self.authorities + self.additionals


def dns_name(data, offset):
    """Read a possibly compressed DNS name and return ``(name, next_offset)``."""
    labels = []
    next_offset = None
    visited = set()

    while True:
        if offset >= len(data) or offset in visited:
            raise ValueError("invalid DNS name")
        visited.add(offset)
        length = data[offset]
        offset += 1

        if length == 0:
            if next_offset is None:
                next_offset = offset
            return ".".join(labels) + ".", next_offset

        if length & 0xc0 == 0xc0:
            if offset >= len(data):
                raise ValueError("truncated DNS pointer")
            pointer = ((length & 0x3f) << 8) | data[offset]
            offset += 1
            if next_offset is None:
                next_offset = offset
            offset = pointer
            continue

        if length & 0xc0 or offset + length > len(data):
            raise ValueError("invalid DNS label")
        labels.append(data[offset:offset + length].decode("ascii", "replace"))
        offset += length


def _decode_name_rdata(data, start, end):
    name, next_offset = dns_name(data, start)
    if next_offset > end:
        raise ValueError("DNS name exceeds record data")
    return name


def _decode_txt_rdata(data):
    entries = []
    offset = 0
    while offset < len(data):
        length = data[offset]
        offset += 1
        if offset + length > len(data):
            raise ValueError("truncated TXT entry")
        entries.append(data[offset:offset + length])
        offset += length
    return entries


def _decode_rdata(data, rrtype, start, end):
    raw = data[start:end]
    if rrtype == 1:
        if len(raw) != 4:
            raise ValueError("invalid A record")
        return str(ipaddress.ip_address(raw))
    if rrtype == 28:
        if len(raw) != 16:
            raise ValueError("invalid AAAA record")
        return str(ipaddress.ip_address(raw))
    if rrtype in (2, 5, 12):
        return _decode_name_rdata(data, start, end)
    if rrtype == 16:
        return {"entries": _decode_txt_rdata(raw)}
    if rrtype == 33:
        if len(raw) < 6:
            raise ValueError("truncated SRV record")
        priority, weight, port = struct.unpack("!HHH", raw[:6])
        return {
            "priority": priority,
            "weight": weight,
            "port": port,
            "target": _decode_name_rdata(data, start + 6, end),
        }
    if rrtype == 47:
        name, next_offset = dns_name(data, start)
        if next_offset > end:
            raise ValueError("invalid NSEC record")
        return {"next": name, "bitmap": data[next_offset:end]}
    return raw


def parse_mdns_packet(data):
    """Parse all mDNS sections, including compressed names and known RDATA."""
    if len(data) < 12:
        raise ValueError("truncated DNS header")

    identifier, flags, questions, answers, authorities, additionals = struct.unpack("!6H", data[:12])
    offset = 12
    parsed_questions = []
    for _ in range(questions):
        name, offset = dns_name(data, offset)
        if offset + 4 > len(data):
            raise ValueError("truncated DNS question")
        rrtype, rrclass = struct.unpack("!HH", data[offset:offset + 4])
        offset += 4
        parsed_questions.append(MdnsQuestion(name, rrtype, rrclass))

    def parse_records(count, section):
        nonlocal offset
        records = []
        for _ in range(count):
            name, offset = dns_name(data, offset)
            if offset + 10 > len(data):
                raise ValueError("truncated DNS record header")
            rrtype, rrclass, ttl, rdlength = struct.unpack("!HHIH", data[offset:offset + 10])
            offset += 10
            end = offset + rdlength
            if end > len(data):
                raise ValueError("truncated DNS record data")
            raw_rdata = data[offset:end]
            rdata = _decode_rdata(data, rrtype, offset, end)
            records.append(MdnsResourceRecord(name, rrtype, rrclass, ttl, rdata, raw_rdata, section))
            offset = end
        return tuple(records)

    return MdnsPacket(
        identifier,
        flags,
        tuple(parsed_questions),
        parse_records(answers, "answer"),
        parse_records(authorities, "authority"),
        parse_records(additionals, "additional"),
    )


def _text(value):
    return value.decode("utf-8", "replace")


def txt_attributes(record):
    """Return TXT strings and key/value attributes from a TXT record."""
    if record.rrtype != 16:
        return [], {}
    entries = record.rdata.get("entries", [])
    strings = [_text(entry) for entry in entries]
    attributes = {}
    for entry in strings:
        if "=" in entry:
            key, value = entry.split("=", 1)
            attributes[key] = value
        else:
            attributes[entry] = None
    return strings, attributes


def _same_name(left, right):
    return left.rstrip(".").lower() == right.rstrip(".").lower()


class MdnsProtocolDecoder:
    """Base class for protocol-specific mDNS decoders."""

    name = None

    def decode(self, packet):
        raise NotImplementedError


class SpotifyConnectDecoder(MdnsProtocolDecoder):
    """Decode the DNS-SD records used by Spotify Connect devices."""

    name = "spotify-connect"
    service_type = "_spotify-connect._tcp.local."

    @staticmethod
    def _is_instance_name(name):
        suffix = "." + SpotifyConnectDecoder.service_type.rstrip(".")
        return name.lower().endswith(suffix.lower())

    def decode(self, packet):
        records = packet.records
        service_type = self.service_type
        ptr_records = [
            record for record in records
            if record.rrtype == 12 and _same_name(record.name, service_type)
        ]
        instance_names = {record.rdata for record in ptr_records}

        # A response can be assembled from the local DNS cache and omit PTR;
        # SRV/TXT owners still identify a Spotify Connect service instance.
        instance_names.update(
            record.name for record in records
            if record.rrtype in (16, 33) and self._is_instance_name(record.name)
        )

        service_queries = [
            question for question in packet.questions
            if _same_name(question.name, service_type)
        ]
        if not instance_names:
            if not service_queries:
                return []
            return [{
                "protocol": self.name,
                "service": service_type,
                "query": True,
                "query_types": [question.type_name for question in service_queries],
            }]

        decoded = []
        for instance_name in sorted(instance_names, key=str.lower):
            srv_records = [
                record for record in records
                if record.rrtype == 33 and _same_name(record.name, instance_name)
            ]
            txt_records = [
                record for record in records
                if record.rrtype == 16 and _same_name(record.name, instance_name)
            ]
            srv = srv_records[0].rdata if srv_records else None
            target = srv.get("target") if srv else None
            addresses = sorted({
                record.rdata for record in records
                if record.rrtype in (1, 28) and target and _same_name(record.name, target)
            })

            txt = []
            attributes = {}
            for record in txt_records:
                strings, record_attributes = txt_attributes(record)
                txt.extend(strings)
                attributes.update(record_attributes)

            result = {
                "protocol": self.name,
                "service": service_type,
                "instance": instance_name,
            }
            if srv:
                result["target"] = target
                result["port"] = srv["port"]
                result["priority"] = srv["priority"]
                result["weight"] = srv["weight"]
            if addresses:
                result["addresses"] = addresses
            if txt:
                result["txt"] = txt
            if attributes:
                result["attributes"] = attributes
            decoded.append(result)
        return decoded


MDNS_DECODERS = {
    SpotifyConnectDecoder.name: SpotifyConnectDecoder,
}


def decoder_names():
    return tuple(sorted(MDNS_DECODERS))


def create_decoders(names):
    """Instantiate selected decoders, accepting repeated or flattened values."""
    if not names:
        return []
    if isinstance(names, str):
        names = [names]
    flattened = []
    for value in names:
        if isinstance(value, (list, tuple)):
            flattened.extend(value)
        else:
            flattened.extend(str(value).split(","))
    if "all" in flattened:
        flattened = list(decoder_names())

    decoders = []
    seen = set()
    for name in flattened:
        if name not in MDNS_DECODERS:
            raise ValueError("unknown mDNS decoder: %s" % name)
        if name not in seen:
            decoders.append(MDNS_DECODERS[name]())
            seen.add(name)
    return decoders


def decode_mdns(data, decoders):
    if isinstance(decoders, str) or (decoders and isinstance(decoders[0], str)):
        decoders = create_decoders(decoders)
    packet = parse_mdns_packet(data)
    decoded = []
    for decoder in decoders:
        for result in decoder.decode(packet):
            decoded.append(result)
    return decoded


def protocol_description(data, decoders):
    decoded = decode_mdns(data, decoders)
    return " ".join(
        "mDNS %s decoded: %s" % (result.get("protocol", "protocol"), json.dumps(result, sort_keys=True, separators=(",", ":")))
        for result in decoded
    )
