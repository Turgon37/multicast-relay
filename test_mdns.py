import struct

import mdns


def dns_name(name):
    return b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.rstrip(".").split(".")) + b"\0"


def resource(name, rrtype, rdata, ttl=120):
    return dns_name(name) + struct.pack("!HHIH", rrtype, 1, ttl, len(rdata)) + rdata


def txt(*entries):
    return b"".join(bytes([len(entry)]) + entry for entry in entries)


def spotify_response():
    service = "_spotify-connect._tcp.local."
    instance = "Kitchen._spotify-connect._tcp.local."
    host = "kitchen.local."
    answers = b"".join([
        resource(service, 12, dns_name(instance)),
        resource(instance, 33, struct.pack("!HHH", 0, 0, 443) + dns_name(host)),
        resource(instance, 16, txt(
            b"CPath=/spotifyconnect",
            b"VERSION=1.0",
            b"DeviceID=AA:BB:CC:DD",
            b"Name=Kitchen",
            b"Brand=Example",
        )),
        resource(host, 1, b"\xc0\x00\x02\x0a"),
        resource(host, 28, bytes.fromhex("20010db8000000000000000000000001")),
    ])
    return struct.pack("!6H", 0, 0x8400, 0, 5, 0, 0) + answers


def test_spotify_connect_decoder_decodes_dns_sd_records():
    packet = mdns.parse_mdns_packet(spotify_response())
    result = mdns.SpotifyConnectDecoder().decode(packet)

    assert result == [{
        "protocol": "spotify-connect",
        "service": "_spotify-connect._tcp.local.",
        "instance": "Kitchen._spotify-connect._tcp.local.",
        "target": "kitchen.local.",
        "port": 443,
        "priority": 0,
        "weight": 0,
        "addresses": ["192.0.2.10", "2001:db8::1"],
        "txt": [
            "CPath=/spotifyconnect",
            "VERSION=1.0",
            "DeviceID=AA:BB:CC:DD",
            "Name=Kitchen",
            "Brand=Example",
        ],
        "attributes": {
            "CPath": "/spotifyconnect",
            "VERSION": "1.0",
            "DeviceID": "AA:BB:CC:DD",
            "Name": "Kitchen",
            "Brand": "Example",
        },
    }]


def test_spotify_connect_decoder_decodes_service_query():
    service = dns_name("_spotify-connect._tcp.local.")
    packet = struct.pack("!6H", 123, 0, 1, 0, 0, 0) + service + struct.pack("!HH", 12, 1)

    result = mdns.decode_mdns(packet, mdns.create_decoders(["spotify-connect"]))

    assert result == [{
        "protocol": "spotify-connect",
        "service": "_spotify-connect._tcp.local.",
        "query": True,
        "query_types": ["PTR"],
    }]


def test_decoder_selection_accepts_multiple_and_repeated_values():
    decoders = mdns.create_decoders([["spotify-connect"], ["spotify-connect"]])

    assert [decoder.name for decoder in decoders] == ["spotify-connect"]
    assert "mDNS spotify-connect decoded:" in mdns.protocol_description(spotify_response(), decoders)
