#!/usr/bin/env python

import argparse
import binascii
import errno
import json
import os
import re
import select
import signal
import socket
import struct
import sys
import threading
import time
import ctypes
import mdns

# Al Smith <ajs@aeschi.eu> January 2018
# https://github.com/alsmith/multicast-relay

class Logger():
    def __init__(self, foreground, logfile, verbose, debug):
        self.verbose = verbose
        self.debugEnabled = debug

        try:
            import logging
            import logging.handlers
            self.loggingAvailable = True

            logger = logging.getLogger()
            syslog_handler = logging.handlers.SysLogHandler()
            syslog_handler.setFormatter(logging.Formatter(fmt='%(name)s[%(process)d] %(levelname)s: %(message)s'))
            logger.addHandler(syslog_handler)

            if foreground:
                stream_handler = logging.StreamHandler(sys.stdout)
                stream_handler.setFormatter(logging.Formatter(fmt='%(asctime)s %(name)s %(levelname)s: %(message)s', datefmt='%b-%d %H:%M:%S'))
                logger.addHandler(stream_handler)

            if logfile:
                file_handler = logging.FileHandler(logfile)
                file_handler.setFormatter(logging.Formatter(fmt='%(asctime)s %(name)s %(levelname)s: %(message)s', datefmt='%b-%d %H:%M:%S'))
                logger.addHandler(file_handler)

            if debug:
                logger.setLevel(logging.DEBUG)
            elif verbose:
                logger.setLevel(logging.INFO)
            else:
                logger.setLevel(logging.WARN)

        except ImportError:
            self.loggingAvailable = False

    def info(self, *args, **kwargs):
        if self.loggingAvailable:
            import logging
            logging.getLogger(__file__).info(*args, **kwargs)
        elif self.verbose:
            print(args, kwargs)

    def debug(self, *args, **kwargs):
        if self.loggingAvailable:
            import logging
            logging.getLogger(__file__).debug(*args, **kwargs)
        elif self.debugEnabled:
            print(args, kwargs)

    def warning(self, *args, **kwargs):
        if self.loggingAvailable:
            import logging
            logging.getLogger(__file__).warning(*args, **kwargs)
        else:
            print(args, kwargs)

def applyTimezone(logger=None):
    timezone = os.environ.get('TZ')
    if not timezone or not hasattr(time, 'tzset'):
        return

    try:
        time.tzset()
        if logger:
            logger.info('Using timezone %s for log timestamps' % timezone)
    except Exception as e:
        if logger:
            logger.warning('Failed to apply timezone %s: %s' % (timezone, str(e)))

class Metrics():
    def __init__(self, port):
        self.enabled = port is not None
        if not self.enabled:
            return

        try:
            from prometheus_client import Counter, Gauge, start_http_server
        except ImportError:
            raise RuntimeError('--metrics-port requires the prometheus-client package')

        self.port = port
        self.startHttpServer = start_http_server
        self.packetsReceived = Counter('multicast_relay_packets_received_total',
                                       'Packets received by the relay.', ['source'])
        self.packetsRelayed = Counter('multicast_relay_packets_relayed_total',
                                      'Packets successfully relayed by the relay.', ['destination'])
        self.packetsDropped = Counter('multicast_relay_packets_dropped_total',
                                      'Packets dropped by the relay.', ['reason'])
        self.transmissionErrors = Counter('multicast_relay_packet_transmission_errors_total',
                                          'Packet transmission errors.', ['destination'])
        self.packetProcessingCpu = Counter('multicast_relay_packet_processing_cpu_seconds_total',
                                           'CPU time spent processing packets.', ['source'])
        self.remoteConnections = Gauge('multicast_relay_remote_connections',
                                       'Active remote relay connections.')

    def start(self):
        if self.enabled:
            self.startHttpServer(self.port)

    def packetReceived(self, source):
        if self.enabled:
            self.packetsReceived.labels(source).inc()

    def packetRelayed(self, destination):
        if self.enabled:
            self.packetsRelayed.labels(destination).inc()

    def packetDropped(self, reason):
        if self.enabled:
            self.packetsDropped.labels(reason).inc()

    def packetTransmissionError(self, destination):
        if self.enabled:
            self.transmissionErrors.labels(destination).inc()

    def packetProcessingCpuSeconds(self, source, seconds):
        if self.enabled:
            self.packetProcessingCpu.labels(source).inc(seconds)

    def setRemoteConnections(self, connections):
        if self.enabled:
            self.remoteConnections.set(connections)

class Netifaces():
    def __init__(self, homebrewNetifaces, ifNameStructLen):
        self.homebrewNetifaces = homebrewNetifaces
        self.ifNameStructLen = ifNameStructLen
        if self.homebrewNetifaces:
            Netifaces.AF_LINK = 1
            Netifaces.AF_INET = 2
            self.interfaceAttrs = {}
        else:
            import netifaces
            Netifaces.AF_LINK = netifaces.AF_LINK
            Netifaces.AF_INET = netifaces.AF_INET

    def interfaces(self):
        if self.homebrewNetifaces:
            import array
            import fcntl

            maxInterfaces = 128
            bufsiz = maxInterfaces * 40
            nullByte = b'\0'

            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ifNames = array.array('B', nullByte * bufsiz)
            ifNameLen = struct.unpack('iL', fcntl.ioctl(
                s.fileno(),
                0x8912, # SIOCGIFCONF
                struct.pack('iL', bufsiz, ifNames.buffer_info()[0])
            ))[0]

            if ifNameLen % self.ifNameStructLen != 0:
                print('Do you need to set --ifNameStructLen? %s/%s ought to have a remainder of zero.' % (ifNameLen, self.ifNameStructLen))
                sys.exit(1)

            ifNames = ifNames.tostring()
            for i in range(0, ifNameLen, self.ifNameStructLen):
                name      = ifNames[i:i+16].split(nullByte, 1)[0].decode()
                if not name:
                    print('Cannot determine interface name: do you need to set --ifNameStructLen? %s/%s ought to have a remainder of zero.' % (ifNameLen, self.ifNameStructLen))
                    sys.exit(1)
                ip        = socket.inet_ntoa(fcntl.ioctl(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 0x8915, struct.pack('256s', str(name)))[20:24]) # SIOCGIFADDR
                netmask   = socket.inet_ntoa(fcntl.ioctl(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 0x891b, struct.pack('256s', str(name)))[20:24]) # SIOCGIFNETMASK
                broadcast = socket.inet_ntoa(fcntl.ioctl(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 0x8919, struct.pack('256s', str(name)))[20:24]) # SIOCGIFBRDADDR
                hwaddr    = ':'.join(['%02x' % ord(char) for char in fcntl.ioctl(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 0x8927, struct.pack('256s', str(name)))[18:24]]) # SIOCGIFHWADDR
                self.interfaceAttrs[name] = {Netifaces.AF_LINK: [{'addr': hwaddr}], Netifaces.AF_INET: [{'addr': ip, 'netmask': netmask, 'broadcast': broadcast}]}
            return self.interfaceAttrs.keys()
        else:
            import netifaces
            return netifaces.interfaces()

    def ifaddresses(self, interface):
        if self.homebrewNetifaces:
            return self.interfaceAttrs[interface]
        else:
            import netifaces
            return netifaces.ifaddresses(interface)

class Cipher():
    def __init__(self, key):
        self.key = None
        if not key:
            return

        import Crypto.Cipher.AES
        import hashlib

        self.blockSize = Crypto.Cipher.AES.block_size
        self.key = hashlib.sha256(key.encode()).digest()

    @staticmethod
    def strToInt(s):
        return int(binascii.hexlify(s), 16)

    def encrypt(self, plaintext):
        if not self.key:
            return plaintext

        import Crypto
        import Crypto.Random
        import Crypto.Util.Counter

        iv = Crypto.Random.new().read(self.blockSize)
        ctr = Crypto.Util.Counter.new(128, initial_value=self.strToInt(iv))
        aes = Crypto.Cipher.AES.new(self.key, Crypto.Cipher.AES.MODE_CTR, counter=ctr)
        return iv + aes.encrypt(plaintext)

    def decrypt(self, ciphertext):
        if not self.key:
            return ciphertext

        import Crypto
        import Crypto.Util.Counter

        iv = ciphertext[:self.blockSize]
        ctr = Crypto.Util.Counter.new(128, initial_value=self.strToInt(iv))
        aes = Crypto.Cipher.AES.new(self.key, Crypto.Cipher.AES.MODE_CTR, counter=ctr)
        return aes.decrypt(ciphertext[self.blockSize:])

class PacketRelay():
    MULTICAST_MIN     = '224.0.0.0'
    MULTICAST_MAX     = '239.255.255.255'
    BROADCAST         = '255.255.255.255'
    SSDP_MCAST_ADDR   = '239.255.255.250'
    SSDP_MCAST_PORT   = 1900
    SSDP_UNICAST_PORT = 1901
    MDNS_MCAST_ADDR   = '224.0.0.251'
    MDNS_MCAST_PORT   = 5353
    MAGIC             = b'MRLY'
    IPV4LEN           = len(socket.inet_aton('0.0.0.0'))
    ETH_P_ALL         = 0x0003
    ETH_P_IP          = 0x0800
    ETH_P_8021Q       = 0x8100
    ETH_P_8021AD      = 0x88a8
    PACKET_OUTGOING   = 4
    SO_ATTACH_FILTER  = 26
    SKF_AD_OFF        = 0xfffff000
    SKF_AD_PKTTYPE    = 4

    def __init__(self, interfaces, noTransmitInterfaces, ifFilter, waitForIP, ttl,
                 oneInterface, homebrewNetifaces, ifNameStructLen, allowNonEther,
                 ssdpUnicastAddr, mdnsForceUnicast, masquerade, listen, remote,
                 remotePort, remoteRetry, noRemoteRelay, aes, debug, udp, receiveUdp,
                 receiveLocalOutgoing, mdnsInspect, logger, metrics, mdnsDecoders=None):
        self.interfaces = interfaces
        self.noTransmitInterfaces = noTransmitInterfaces or []

        if ifFilter:
            with open(ifFilter) as fd:
                self.ifFilter = json.loads(fd.read().replace('\n', ' ').strip())
        else:
            self.ifFilter = {}
        self.ssdpUnicastAddr = ssdpUnicastAddr
        self.mdnsForceUnicast = mdnsForceUnicast
        self.wait = waitForIP
        self.ttl = ttl
        self.oneInterface = oneInterface
        self.allowNonEther = allowNonEther
        self.masquerade = masquerade or []
        self.udp = udp
        self.receiveUdp = receiveUdp
        self.receiveLocalOutgoing = receiveLocalOutgoing
        self.mdnsInspect = mdnsInspect
        self.mdnsDecoders = mdns.create_decoders(mdnsDecoders)
        self.running = True

        self.nif = Netifaces(homebrewNetifaces, ifNameStructLen)
        self.logger = logger
        self.metrics = metrics

        self.transmitters = []
        self.receivers = []
        self.receiverMetadata = {}
        self.etherAddrs = {}
        self.etherType = struct.pack('!H', 0x0800)
        self.udpMaxLength = 1458

        self.recentChecksums = []

        self.bindings = set()
        self.outgoingBindings = set()

        self.listenAddr = []
        if listen:
            for addr in listen:
                components = addr.split('/')
                if len(components) == 1:
                    components.append('32')
                if not components[1].isdigit():
                    raise ValueError('--listen netmask is not an integer')
                if int(components[1]) not in range(0, 33):
                    raise ValueError('--listen netmask specifies an invalid netmask')
                self.listenAddr.append(components)

        self.listenSock = None
        if remote:
            self.remoteAddrs = list(map(lambda remote: {'addr': remote, 'socket': None, 'connecting': False, 'connectFailure': None}, remote))
        else:
            self.remoteAddrs = []
        self.remotePort = remotePort
        self.remoteRetry = remoteRetry
        self.noRemoteRelay = noRemoteRelay
        self.aes = Cipher(aes)
        self.debug = debug

        self.remoteConnections = []
        self.metrics.setRemoteConnections(0)

        if self.listenAddr:
            self.listenSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listenSock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listenSock.bind(('0.0.0.0', self.remotePort))
            self.listenSock.listen(0)
        elif self.remoteAddrs:
            self.connectRemotes()

    @staticmethod
    def htons(value):
        return socket.htons(value)

    @staticmethod
    def bpfStatement(code, k):
        return {'code': code, 'jt': 0, 'jf': 0, 'k': k}

    @staticmethod
    def bpfJump(code, k, jtLabel=None, jfLabel=None):
        return {'code': code, 'jtLabel': jtLabel, 'jfLabel': jfLabel, 'k': k}

    @staticmethod
    def bpfLabel(name):
        return {'label': name}

    @staticmethod
    def assembleBpf(program):
        labelIndexes = {}
        instructions = []

        for entry in program:
            if 'label' in entry:
                labelIndexes[entry['label']] = len(instructions)
            else:
                instructions.append(entry)

        assembled = []
        for index, entry in enumerate(instructions):
            jt = entry.get('jt', 0)
            jf = entry.get('jf', 0)

            if entry.get('jtLabel') is not None:
                jt = labelIndexes[entry['jtLabel']] - index - 1
            if entry.get('jfLabel') is not None:
                jf = labelIndexes[entry['jfLabel']] - index - 1

            assembled.append((entry['code'], jt, jf, entry['k']))

        return assembled

    @staticmethod
    def buildOutgoingBpf(bindings):
        # Linux classic BPF opcodes
        bpfLd = 0x00
        bpfLdx = 0x01
        bpfJmp = 0x05
        bpfRet = 0x06
        bpfW = 0x00
        bpfH = 0x08
        bpfB = 0x10
        bpfAbs = 0x20
        bpfInd = 0x40
        bpfMsh = 0xa0
        bpfJeq = 0x10
        bpfK = 0x00

        groupedBindings = {}
        for addr, port in sorted(bindings):
            groupedBindings.setdefault(addr, set()).add(port)

        def appendMatchBlock(program, labelPrefix, ipOffset, portOffset):
            items = list(groupedBindings.items())
            for index, (addr, ports) in enumerate(items):
                nextLabel = '%s_ip_%d' % (labelPrefix, index + 1)
                checkPortsLabel = '%s_ports_%d' % (labelPrefix, index)
                program.append(PacketRelay.bpfStatement(bpfLd | bpfW | bpfAbs, ipOffset))
                program.append(PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK,
                                                   PacketRelay.ip2long(addr),
                                                   jtLabel=checkPortsLabel,
                                                   jfLabel=nextLabel if index + 1 < len(groupedBindings) else 'reject'))
                program.append(PacketRelay.bpfLabel(checkPortsLabel))
                ports = sorted(ports)
                for portIndex, port in enumerate(ports):
                    program.append(PacketRelay.bpfStatement(bpfLd | bpfH | bpfInd, portOffset))
                    program.append(PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK,
                                                       port,
                                                       jtLabel='accept',
                                                       jfLabel=(nextLabel if index + 1 < len(items) else 'reject') if portIndex + 1 == len(ports) else None))
                if index + 1 < len(groupedBindings):
                    program.append(PacketRelay.bpfLabel(nextLabel))

        program = [
            PacketRelay.bpfStatement(bpfLd | bpfW | bpfAbs, PacketRelay.SKF_AD_OFF + PacketRelay.SKF_AD_PKTTYPE),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, PacketRelay.PACKET_OUTGOING, jfLabel='reject'),
            PacketRelay.bpfStatement(bpfLd | bpfH | bpfAbs, 12),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, PacketRelay.ETH_P_IP, jtLabel='plain_ipv4'),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, PacketRelay.ETH_P_8021Q, jtLabel='vlan_ipv4'),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, PacketRelay.ETH_P_8021AD, jtLabel='vlan_ipv4'),
            PacketRelay.bpfLabel('plain_ipv4'),
            PacketRelay.bpfStatement(bpfLd | bpfB | bpfAbs, 23),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, socket.IPPROTO_UDP, jfLabel='reject'),
            PacketRelay.bpfStatement(bpfLdx | bpfB | bpfMsh, 14),
        ]
        appendMatchBlock(program, 'plain', 30, 16)

        program.extend([
            PacketRelay.bpfLabel('vlan_ipv4'),
            PacketRelay.bpfStatement(bpfLd | bpfH | bpfAbs, 16),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, PacketRelay.ETH_P_IP, jfLabel='reject'),
            PacketRelay.bpfStatement(bpfLd | bpfB | bpfAbs, 27),
            PacketRelay.bpfJump(bpfJmp | bpfJeq | bpfK, socket.IPPROTO_UDP, jfLabel='reject'),
            PacketRelay.bpfStatement(bpfLdx | bpfB | bpfMsh, 18),
        ])
        appendMatchBlock(program, 'vlan', 34, 20)

        program.extend([
            PacketRelay.bpfLabel('accept'),
            PacketRelay.bpfStatement(bpfRet | bpfK, 0xffff),
            PacketRelay.bpfLabel('reject'),
            PacketRelay.bpfStatement(bpfRet | bpfK, 0),
        ])

        return PacketRelay.assembleBpf(program)

    @staticmethod
    def attachBpf(sock, instructions):
        class SockFilter(ctypes.Structure):
            _fields_ = [('code', ctypes.c_ushort),
                        ('jt', ctypes.c_ubyte),
                        ('jf', ctypes.c_ubyte),
                        ('k', ctypes.c_uint32)]

        class SockFprog(ctypes.Structure):
            _fields_ = [('len', ctypes.c_ushort),
                        ('filter', ctypes.POINTER(SockFilter))]

        filters = (SockFilter * len(instructions))(*[SockFilter(*instruction) for instruction in instructions])
        program = SockFprog(len=len(instructions), filter=filters)
        libc = ctypes.CDLL(None, use_errno=True)

        result = libc.setsockopt(sock.fileno(),
                                 socket.SOL_SOCKET,
                                 PacketRelay.SO_ATTACH_FILTER,
                                 ctypes.byref(program),
                                 ctypes.sizeof(program))
        if result != 0:
            errnoValue = ctypes.get_errno()
            raise OSError(errnoValue, os.strerror(errnoValue))

    @staticmethod
    def unpackPacketType(sockaddr):
        if isinstance(sockaddr, tuple) and len(sockaddr) >= 3:
            return sockaddr[2]
        return None

    @staticmethod
    def ethernetPayload(frame):
        if len(frame) < 14:
            return None

        etherType = struct.unpack('!H', frame[12:14])[0]
        payloadOffset = 14
        if etherType in (PacketRelay.ETH_P_8021Q, PacketRelay.ETH_P_8021AD):
            if len(frame) < 18:
                return None
            etherType = struct.unpack('!H', frame[16:18])[0]
            payloadOffset = 18

        if etherType != PacketRelay.ETH_P_IP or len(frame) < payloadOffset + 20:
            return None

        return frame[payloadOffset:]

    def setupOutgoingReceivers(self):
        if not self.receiveLocalOutgoing:
            return

        if 'AF_PACKET' not in dir(socket):
            raise RuntimeError('--receiveLocalOutgoing requires AF_PACKET support')

        outgoingBindings = sorted((addr, port) for (addr, port) in self.bindings if PacketRelay.isMulticast(addr))
        if not outgoingBindings:
            self.logger.info('No multicast bindings available for outgoing receive sockets')
            return

        self.outgoingBindings = set(outgoingBindings)
        instructions = PacketRelay.buildOutgoingBpf(outgoingBindings)
        self.logger.info('Outgoing receive bindings: %s' % ', '.join('%s:%d' % (addr, port) for (addr, port) in outgoingBindings))
        if self.debug:
            self.logger.debug('Outgoing receive BPF program has %d instructions' % len(instructions))
        configuredInterfaces = set()

        for interface in self.interfaces:
            (ifname, _, _, _, _) = self.getInterface(interface)
            if ifname in configuredInterfaces:
                continue
            configuredInterfaces.add(ifname)

            self.logger.info('Configuring outgoing receive socket on %s for %s multicast binding%s' % (ifname,
                                                                                                        len(outgoingBindings),
                                                                                                        len(outgoingBindings) != 1 and 's' or ''))
            rx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(PacketRelay.ETH_P_ALL))
            rx.bind((ifname, 0))
            PacketRelay.attachBpf(rx, instructions)
            if self.debug:
                self.logger.debug('Attached outgoing receive BPF to %s' % ifname)
            self.receivers.append(rx)
            self.receiverMetadata[rx] = {'kind': 'outgoing', 'interface': ifname}

    def connectRemotes(self):
        for remote in self.remoteAddrs:
            if remote['socket']:
                continue

            # Attempt reconnection at most once every N seconds
            if remote['connectFailure'] and remote['connectFailure'] > time.time()-self.remoteRetry:
                return

            remoteConnection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            remoteConnection.setblocking(0)
            self.logger.info('REMOTE: Connecting to remote %s' % remote['addr'])
            remote['connecting'] = True
            try:
                remoteConnection.connect((remote['addr'], self.remotePort))
            except socket.error as e:
                if e.errno == errno.EINPROGRESS:
                    remote['socket'] = remoteConnection
                    self.metrics.setRemoteConnections(len(self.remoteSockets()))
                else:
                    remote['connecting'] = False
                    remote['connectFailure'] = time.time()

    def removeConnection(self, s):
        if s in self.remoteConnections:
            self.remoteConnections.remove(s)
            self.metrics.setRemoteConnections(len(self.remoteSockets()))
            return

        for remote in self.remoteAddrs:
            if remote['socket'] == s:
                remote['socket'] = None
                remote['connecting'] = False
                remote['connectFailure'] = time.time()
                self.metrics.setRemoteConnections(len(self.remoteSockets()))

    def remoteSockets(self):
        return self.remoteConnections + list(map(lambda remote: remote['socket'], filter(lambda remote: remote['socket'], self.remoteAddrs)))

    def addListener(self, addr, port, service):
        if self.isMulticast(addr):
            receiveSocketType = self.receiveUdp and 'udp' or 'raw'
        else:
            receiveSocketType = 'raw'
        self.logger.info('Configuring %s receive socket for %s:%s%s' % (receiveSocketType,
                                                                        addr,
                                                                        port,
                                                                        service and ' (%s)' % service or ''))

        if self.isBroadcast(addr):
            self.etherAddrs[addr] = self.broadcastIpToMac(addr)
        elif self.isMulticast(addr):
            self.etherAddrs[addr] = self.multicastIpToMac(addr)
        else:
            # unicast -- we don't know yet which IP we'll want to send to
            self.etherAddrs[addr] = None

            rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_UDP)
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rx.bind((addr, port))
            self.receivers.append(rx)

        # Set up the receiving socket and corresponding IP and interface information.
        # One receiving socket is required per multicast address. But for extra
        # fun, one receiving socket for each network interface, if we're
        # intercepting broadcast packets.
        if self.isMulticast(addr):
            if self.receiveUdp:
                rx = None
            else:
                rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_UDP)
                rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        for interface in self.interfaces:
            (ifname, mac, ip, netmask, broadcast) = self.getInterface(interface)

            # Add this interface to the receiving socket's list.
            if self.isBroadcast(addr):
                rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_UDP)
                rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                rx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

                if 'SO_BINDTODEVICE' not in dir(socket):
                    socket.SO_BINDTODEVICE = 25

                rx.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, ifname.encode('utf-8'))

                rx.bind(('0.0.0.0', port))

                self.receivers.append(rx)
                self.receiverMetadata[rx] = {'kind': 'broadcast_raw', 'addr': broadcast, 'port': port, 'interface': ifname}
                self.bindings.add((broadcast, port))
                listenIP = '255.255.255.255'

            elif self.isMulticast(addr):
                if self.receiveUdp:
                    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if hasattr(socket, 'SO_REUSEPORT'):
                        rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    if hasattr(socket, 'IP_RECVTTL'):
                        rx.setsockopt(socket.IPPROTO_IP, socket.IP_RECVTTL, 1)
                    if 'SO_BINDTODEVICE' not in dir(socket):
                        socket.SO_BINDTODEVICE = 25
                    rx.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, ifname.encode('utf-8'))
                    rx.bind(('0.0.0.0', port))

                packedAddress = struct.pack('4s4s', socket.inet_aton(addr), socket.inet_aton(ip))
                rx.setsockopt(socket.SOL_IP, socket.IP_ADD_MEMBERSHIP, packedAddress)
                listenIP = addr
                if self.receiveUdp:
                    self.receivers.append(rx)
                    self.receiverMetadata[rx] = {'kind': 'udp', 'addr': addr, 'port': port, 'interface': ifname}
            else:
                listenIP = addr

            # Generate a transmitter socket. Each interface
            # requires its own transmitting socket.
            if interface not in self.noTransmitInterfaces:
                transmitSocketType = self.udp and 'udp' or 'raw'
                self.logger.info('Configuring %s transmit socket on %s for %s:%s%s' % (transmitSocketType,
                                                                                        ifname,
                                                                                        listenIP,
                                                                                        port,
                                                                                        service and ' (%s)' % service or ''))
                sourcePort = None
                if self.udp:
                    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                    tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                    tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
                    tx.bind((ip, 0))
                    sourcePort = tx.getsockname()[1]
                    if self.debug:
                        self.logger.debug('UDP transmit socket multicast loopback enabled')
                else:
                    tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
                    tx.bind((ifname, 0))

                self.transmitters.append({'relay': {'addr': listenIP, 'port': port}, 'interface': ifname, 'addr': ip, 'mac': mac, 'netmask': netmask, 'broadcast': broadcast, 'socket': tx, 'sourcePort': sourcePort, 'service': service})

        if self.isMulticast(addr):
            if not self.receiveUdp:
                self.receivers.append(rx)
                rx.bind((addr, port))
        self.bindings.add((addr, port))

    @staticmethod
    def unicastIpToMac(ip, procNetArp=None):
        """
        Return the mac address (as a string) of ip
        If procNetArp is not None, then it will be used instead
        of reading /proc/net/arp (useful for unit tests).
        """
        if procNetArp:
            arpTable = procNetArp
        else:
            # The arp table should be fairly small -- read it all in one go
            with open('/proc/net/arp', 'r') as fd:
                arpTable = fd.read()

        # Format:
        # IP address       HW type     Flags       HW address            Mask     Device
        # 192.168.0.1      0x1         0x2         18:90:22:bf:3c:23     *        wlp2s0
        matches = re.findall(r'(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\s.*\s(([a-fA-F\d]{1,2}\:){5}[a-fA-F\d]{1,2})', arpTable)

        # We end up with tuples of 3 groups: (ip, mac, one_of_the_mac_sub_group)
        # We remove the 3rd one which allows us to create a dictionary:
        ip2mac = dict([t[0:2] for t in matches])

        # Default to None if key not in dict
        return ip2mac.get(ip, None)

    @staticmethod
    def unicast_ip2mac_str(ip, proc_net_arp_content=None):
        return PacketRelay.unicastIpToMac(ip, procNetArp=proc_net_arp_content)

    @staticmethod
    def net_checksum(data):
        if isinstance(data, str):
            data = data.encode('latin-1')

        if len(data) % 2:
            data += struct.pack('x')

        checksum = 0
        for i in range(0, len(data), 2):
            checksum += struct.unpack('!H', data[i:i+2])[0]

        while checksum > 0xffff:
            checksum = (checksum & 0xffff) + ((checksum - (checksum & 0xffff)) >> 16)

        return ~checksum & 0xffff

    @staticmethod
    def modifyUdpPacket(data, ipHeaderLength, srcAddr=None, srcPort=None, dstAddr=None, dstPort=None):
        stringInput = isinstance(data, str)
        if stringInput:
            data = data.encode('latin-1')

        srcAddr = srcAddr if srcAddr else socket.inet_ntoa(data[12:16])
        dstAddr = dstAddr if dstAddr else socket.inet_ntoa(data[16:20])

        srcPort = srcPort if srcPort else struct.unpack('!H', data[ipHeaderLength+0:ipHeaderLength+2])[0]
        dstPort = dstPort if dstPort else struct.unpack('!H', data[ipHeaderLength+2:ipHeaderLength+4])[0]

        udpData = data[ipHeaderLength+8:]
        udpLength = 8 + len(udpData)
        totalLength = ipHeaderLength + udpLength
        ipHeader = data[:2] + struct.pack('!H', totalLength) + data[4:10] + struct.pack('!H', 0) \
            + socket.inet_aton(srcAddr) + socket.inet_aton(dstAddr) + data[20:ipHeaderLength]
        udpHeader = struct.pack('!4H', srcPort, dstPort, udpLength, 0)
        udpHeader = PacketRelay.computeUDPChecksum(ipHeader, udpHeader, udpData)
        ipChecksum = PacketRelay.net_checksum(ipHeader)
        packet = ipHeader[:10] + struct.pack('!H', ipChecksum) + ipHeader[12:] + udpHeader + udpData

        if stringInput:
            return packet.decode('latin-1')
        return packet

    @staticmethod
    def modify_udp_packet(data, ipHeaderLength, newSrcAddr=None, newSrcPort=None, newDstAddr=None, newDstPort=None):
        return PacketRelay.modifyUdpPacket(data, ipHeaderLength,
                                           srcAddr=newSrcAddr,
                                           srcPort=newSrcPort,
                                           dstAddr=newDstAddr,
                                           dstPort=newDstPort)

    @staticmethod
    def dnsName(data, offset):
        labels = []
        nextOffset = None
        visited = set()

        while True:
            if offset >= len(data) or offset in visited:
                raise ValueError('invalid DNS name')
            visited.add(offset)
            length = data[offset]
            offset += 1

            if length == 0:
                if nextOffset is None:
                    nextOffset = offset
                return '.'.join(labels) + '.', nextOffset

            if length & 0xc0 == 0xc0:
                if offset >= len(data):
                    raise ValueError('truncated DNS pointer')
                pointer = ((length & 0x3f) << 8) | data[offset]
                offset += 1
                if nextOffset is None:
                    nextOffset = offset
                offset = pointer
                continue

            if length & 0xc0 or offset + length > len(data):
                raise ValueError('invalid DNS label')
            labels.append(data[offset:offset + length].decode('ascii', 'replace'))
            offset += length

    @staticmethod
    def dnsDescription(data):
        if len(data) < 12:
            raise ValueError('truncated DNS header')

        (identifier, flags, questions, answers, authorities, additionals) = struct.unpack('!6H', data[:12])
        if not questions:
            return '%d %d/%d/%d (%d)' % (identifier, answers, authorities, additionals, len(data))

        (name, offset) = PacketRelay.dnsName(data, 12)
        if offset + 4 > len(data):
            raise ValueError('truncated DNS question')
        (queryType, queryClass) = struct.unpack('!HH', data[offset:offset + 4])
        queryTypes = {1: 'A', 12: 'PTR', 16: 'TXT', 28: 'AAAA', 33: 'SRV', 255: 'ANY'}
        queryType = queryTypes.get(queryType, 'TYPE%d' % queryType)
        queryMarker = ' (QM)' if queryClass & 0x8000 else ''

        if flags & 0x8000:
            return '%d %d/%d/%d %s %s (%d)' % (identifier, answers, authorities, additionals, queryType, name, len(data))
        return '%d %s%s? %s (%d)' % (identifier, queryType, queryMarker, name, len(data))

    @staticmethod
    def dnsRecordTypeName(rrtype):
        recordTypes = {1: 'A', 12: 'PTR', 16: 'TXT', 28: 'AAAA', 33: 'SRV', 41: 'OPT', 47: 'NSEC', 255: 'ANY'}
        return recordTypes.get(rrtype, 'TYPE%d' % rrtype)

    @staticmethod
    def dnsClassName(rrclass):
        classNames = {1: 'IN'}
        className = classNames.get(rrclass & 0x7fff, 'CLASS%d' % (rrclass & 0x7fff))
        return '%s/%s' % (className, rrclass & 0x8000 and 'QU' or 'QM')

    @staticmethod
    def mdnsDescription(data):
        if len(data) < 12:
            raise ValueError('truncated DNS header')

        (identifier, flags, questions, answers, authorities, additionals) = struct.unpack('!6H', data[:12])
        qr = flags & 0x8000 and 'R' or 'Q'
        opcodeNames = {0: 'QUERY', 1: 'IQUERY', 2: 'STATUS', 4: 'NOTIFY', 5: 'UPDATE'}
        opcode = opcodeNames.get((flags >> 11) & 0x0f, 'OPCODE%d' % ((flags >> 11) & 0x0f))

        parts = ['ID=%d' % identifier,
                 'QR=%s' % qr,
                 'OPCODE=%s' % opcode,
                 'QDCOUNT=%d' % questions,
                 'ANCOUNT=%d' % answers,
                 'NSCOUNT=%d' % authorities,
                 'ARCOUNT=%d' % additionals]

        offset = 12
        for index in range(questions):
            (name, offset) = PacketRelay.dnsName(data, offset)
            if offset + 4 > len(data):
                raise ValueError('truncated DNS question')
            (queryType, queryClass) = struct.unpack('!HH', data[offset:offset + 4])
            offset += 4
            parts.append('QNAME[%d]=%s' % (index, name))
            parts.append('QTYPE[%d]=%s' % (index, PacketRelay.dnsRecordTypeName(queryType)))
            parts.append('QCLASS[%d]=%s' % (index, PacketRelay.dnsClassName(queryClass)))

        return ' '.join(parts)

    @staticmethod
    def parseMdnsPacket(data):
        return mdns.parse_mdns_packet(data)

    @staticmethod
    def decodeMdns(data, decoders):
        return mdns.decode_mdns(data, decoders)

    @staticmethod
    def mdnsProtocolDescription(data, decoders):
        return mdns.protocol_description(data, decoders)

    @staticmethod
    def packetDescription(data):
        if isinstance(data, str):
            data = data.encode('latin-1')
        if len(data) < 20:
            return 'Malformed IPv4 packet (%d bytes)' % len(data)

        versionAndHeaderLength = data[0]
        if versionAndHeaderLength >> 4 != 4:
            return 'Non-IPv4 packet (%d bytes)' % len(data)
        ipHeaderLength = (versionAndHeaderLength & 0x0f) * 4
        if ipHeaderLength < 20 or len(data) < ipHeaderLength:
            return 'Malformed IPv4 packet (%d bytes)' % len(data)

        srcAddr = socket.inet_ntoa(data[12:16])
        dstAddr = socket.inet_ntoa(data[16:20])
        protocol = data[9]
        if protocol != socket.IPPROTO_UDP or len(data) < ipHeaderLength + 8:
            return 'IP %s > %s: protocol %d, length %d' % (srcAddr, dstAddr, protocol, len(data) - ipHeaderLength)

        (srcPort, dstPort, udpLength, _) = struct.unpack('!4H', data[ipHeaderLength:ipHeaderLength + 8])
        udpDataEnd = min(len(data), ipHeaderLength + udpLength)
        udpData = data[ipHeaderLength + 8:udpDataEnd]
        description = 'UDP, length %d' % len(udpData)
        if srcPort in (53, 5353) or dstPort in (53, 5353):
            try:
                description = PacketRelay.dnsDescription(udpData)
            except ValueError:
                pass

        return 'IP %s.%d > %s.%d: %s' % (srcAddr, srcPort, dstAddr, dstPort, description)

    @staticmethod
    def mdnsSetUnicastBit(data, ipHeaderLength):
        headers = data[:ipHeaderLength+8]
        udpData = data[ipHeaderLength+8:]

        flags = struct.unpack('!H', udpData[2:4])[0]
        if flags & 0x8000 != 0:
            return data

        queries = struct.unpack('!H', udpData[4:6])[0]

        queryCount = 0
        ptr = 12
        while True:
            labelLength = struct.unpack('B', udpData[ptr:ptr+1])[0]
            if not labelLength & 0x3f:
                if labelLength & 0xc0:
                    ptr += 1
                queryCount += 1
                data = struct.unpack('!H', udpData[ptr+3:ptr+5])[0]
                udpData = udpData[:ptr+3] + struct.pack('!H', data | 0x8000) + udpData[ptr+5:]
                if queryCount == queries:
                    break
                ptr += 5
            else:
                ptr += labelLength+1

        return headers + udpData

    @staticmethod
    def calculateIPChecksum(data, ipHeaderLength):
        # Zero out current checksum
        data = data[:10] + struct.pack('!H', 0) + data[12:]

        # Recompute the IP header checksum
        checksum = 0
        for i in range(0, ipHeaderLength, 2):
            checksum += struct.unpack('!H', data[i:i+2])[0]

        while checksum > 0xffff:
            checksum = (checksum & 0xffff) + ((checksum - (checksum & 0xffff)) >> 16)

        return ~checksum & 0xffff

    def rememberIPChecksum(self, checksum):
        self.recentChecksums.append(checksum)
        if len(self.recentChecksums) > 256:
            self.recentChecksums = self.recentChecksums[1:]

    def computeIPChecksum(self, data, ipHeaderLength):
        checksum = PacketRelay.calculateIPChecksum(data, ipHeaderLength)
        self.rememberIPChecksum(checksum)
        return data[:10] + struct.pack('!H', checksum) + data[12:]

    @staticmethod
    def computeUDPChecksum(ipHeader, udpHeader, data):
        pseudoIPHeader = ipHeader[12:20]+struct.pack('x')+ipHeader[9:10]+udpHeader[4:6]

        udpPacket = pseudoIPHeader+udpHeader[:6]+struct.pack('xx')+data
        if len(udpPacket) % 2:
            udpPacket += struct.pack('x')

        # Recompute the UDP header checksum
        checksum = 0
        for i in range(0, len(udpPacket), 2):
            checksum += struct.unpack('!H', udpPacket[i:i+2])[0]

        while checksum > 0xffff:
            checksum = (checksum & 0xffff) + ((checksum - (checksum & 0xffff)) >> 16)

        checksum = ~checksum & 0xffff
        return udpHeader[:6]+struct.pack('!H', checksum)

    def transmitPacket(self, sock, srcMac, destMac, ipHeaderLength, ipPacket):
        ipHeader  = ipPacket[:ipHeaderLength]
        udpHeader = ipPacket[ipHeaderLength:ipHeaderLength+8]
        data      = ipPacket[ipHeaderLength+8:]
        dontFragment = ipPacket[6]
        if isinstance(dontFragment, str):
            dontFragment = ord(dontFragment)
        dontFragment = (dontFragment & 0x40) >> 6

        udpHeader = self.computeUDPChecksum(ipHeader, udpHeader, data)

        for boundary in range(0, len(data), self.udpMaxLength):
            dataFragment = data[boundary:boundary+self.udpMaxLength]
            totalLength = len(ipHeader) + len(udpHeader) + len(dataFragment)
            moreFragments = boundary+self.udpMaxLength < len(data)

            flagsOffset = boundary & 0x1fff
            if moreFragments:
                flagsOffset |= 0x2000
            elif dontFragment:
                flagsOffset |= 0x4000

            ipHeader = ipHeader[:2]+struct.pack('!H', totalLength)+ipHeader[4:6]+struct.pack('!H', flagsOffset)+ipHeader[8:]
            ipPacket = self.computeIPChecksum(ipHeader + udpHeader + dataFragment, ipHeaderLength)

            try:
                if srcMac != binascii.unhexlify('00:00:00:00:00:00'.replace(':', '')):
                    etherPacket = destMac + srcMac + self.etherType + ipPacket
                    sock.send(etherPacket)
                else:
                    sock.send(ipPacket)
            except Exception as e:
                if e.errno == errno.ENXIO:
                    raise
                else:
                    self.logger.info('Error sending packet: %s' % str(e))
                    self.metrics.packetTransmissionError('local')
                    return False

        return True

    @staticmethod
    def transmitUdpPacket(sock, ipHeaderLength, ipPacket):
        dstAddr = socket.inet_ntoa(ipPacket[16:20])
        (_, dstPort, udpLength, _) = struct.unpack('!4H', ipPacket[ipHeaderLength:ipHeaderLength+8])
        udpData = ipPacket[ipHeaderLength+8:ipHeaderLength+udpLength]
        if PacketRelay.isMulticast(dstAddr):
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ipPacket[8])
        sock.sendto(udpData, (dstAddr, dstPort))

    @staticmethod
    def buildUdpIpPacket(srcAddr, srcPort, dstAddr, dstPort, udpData, ttl):
        ipHeaderLength = 20
        udpLength = 8 + len(udpData)
        totalLength = ipHeaderLength + udpLength
        ipHeader = struct.pack('!BBHHHBBH4s4s',
                               0x45,
                               0,
                               totalLength,
                               0,
                               0,
                               ttl,
                               socket.IPPROTO_UDP,
                               0,
                               socket.inet_aton(srcAddr),
                               socket.inet_aton(dstAddr))
        udpHeader = struct.pack('!4H', srcPort, dstPort, udpLength, 0)
        udpHeader = PacketRelay.computeUDPChecksum(ipHeader, udpHeader, udpData)
        checksum = PacketRelay.calculateIPChecksum(ipHeader + udpHeader + udpData, ipHeaderLength)
        ipHeader = ipHeader[:10] + struct.pack('!H', checksum) + ipHeader[12:]
        return ipHeader + udpHeader + udpData

    @staticmethod
    def unpackReceivedTTL(ancdata):
        recvTtlTypes = [getattr(socket, 'IP_TTL', None), getattr(socket, 'IP_RECVTTL', None)]
        recvTtlTypes = [cmsgType for cmsgType in recvTtlTypes if cmsgType is not None]

        for level, cmsgType, cmsgData in ancdata:
            if level != socket.IPPROTO_IP or cmsgType not in recvTtlTypes:
                continue
            if len(cmsgData) >= struct.calcsize('i'):
                return struct.unpack('i', cmsgData[:struct.calcsize('i')])[0]
            if cmsgData:
                return struct.unpack('B', cmsgData[:1])[0]
        return 1

    @staticmethod
    def receiveUdpPacket(sock, dstAddr, dstPort):
        ancbufsize = 0
        if hasattr(socket, 'CMSG_SPACE'):
            ancbufsize = socket.CMSG_SPACE(struct.calcsize('i'))

        if hasattr(sock, 'recvmsg'):
            (udpData, ancdata, _, addr) = sock.recvmsg(10240, ancbufsize)
            ttl = PacketRelay.unpackReceivedTTL(ancdata)
        else:
            (udpData, addr) = sock.recvfrom(10240)
            ttl = 1

        srcAddr = addr[0]
        srcPort = addr[1]
        ipPacket = PacketRelay.buildUdpIpPacket(srcAddr, srcPort, dstAddr, dstPort, udpData, ttl)
        return (ipPacket, srcAddr)

    @staticmethod
    def packetUdpDestination(ipPacket):
        if not ipPacket or len(ipPacket) < 20:
            return None

        versionAndHeaderLength = ipPacket[0]
        if sys.version_info > (3, 0):
            versionAndHeaderLength = bytes([ipPacket[0]])
        ipHeaderLength = (struct.unpack('B', versionAndHeaderLength)[0] & 0x0f) * 4

        if len(ipPacket) < ipHeaderLength + 8 or ipPacket[9] != socket.IPPROTO_UDP:
            return None

        dstAddr = socket.inet_ntoa(ipPacket[16:20])
        dstPort = struct.unpack('!H', ipPacket[ipHeaderLength+2:ipHeaderLength+4])[0]
        return (dstAddr, dstPort)

    @staticmethod
    def isConfiguredOutgoingPacket(packetType, ipPacket, bindings):
        if packetType != PacketRelay.PACKET_OUTGOING:
            return False

        destination = PacketRelay.packetUdpDestination(ipPacket)
        return destination in bindings if destination else False

    def receiveOutgoingPacket(self, sock):
        (frame, sockaddr) = sock.recvfrom(10240)

        packetType = PacketRelay.unpackPacketType(sockaddr)
        ipPacket = PacketRelay.ethernetPayload(frame)
        if not ipPacket or not PacketRelay.isConfiguredOutgoingPacket(packetType, ipPacket, self.outgoingBindings):
            return None

        srcAddr = socket.inet_ntoa(ipPacket[12:16])
        return (ipPacket, srcAddr)

    @staticmethod
    def receiveRawBoundPacket(sock, expectedAddr, expectedPort):
        (data, addr) = sock.recvfrom(10240)
        srcAddr = addr[0]
        destination = PacketRelay.packetUdpDestination(data)
        if destination != (expectedAddr, expectedPort):
            return None
        return (data, srcAddr)

    def match(self, addr, port):
        return ((addr, port)) in self.bindings

    def isOwnUdpPacket(self, srcAddr, srcPort):
        return self.udp and any(tx['addr'] == srcAddr and tx['sourcePort'] == srcPort for tx in self.transmitters)

    def stop(self):
        self.running = False

    def processPacket(self, s, data, addr, receivingSource, receivingInterface, recentSsdpSearchSrc):
        self.metrics.packetReceived(receivingSource)

        eighthDataByte = data[8]
        if sys.version_info > (3, 0):
            eighthDataByte = bytes([data[8]])
        ttl = struct.unpack('B', eighthDataByte)[0]

        if self.ttl:
            data = data[:8] + struct.pack('B', self.ttl) + data[9:]

        # Use IP checksum information to see if we have already seen this
        # packet, since once we have retransmitted it on an interface
        # we know that we will see it once again on that interface.
        ipChecksum = struct.unpack('!H', data[10:12])[0]
        if ipChecksum in self.recentChecksums:
            self.metrics.packetDropped('duplicate')
            return recentSsdpSearchSrc

        srcAddr = socket.inet_ntoa(data[12:16])
        dstAddr = socket.inet_ntoa(data[16:20])

        firstDataByte = data[0]
        if sys.version_info > (3, 0):
            firstDataByte = bytes([data[0]])
        ipHeaderLength = (struct.unpack('B', firstDataByte)[0] & 0x0f) * 4
        srcPort = struct.unpack('!H', data[ipHeaderLength+0:ipHeaderLength+2])[0]
        dstPort = struct.unpack('!H', data[ipHeaderLength+2:ipHeaderLength+4])[0]

        if getattr(self, 'mdnsInspect', False) and dstAddr == PacketRelay.MDNS_MCAST_ADDR and dstPort == PacketRelay.MDNS_MCAST_PORT:
            try:
                self.logger.debug('mDNS received on %s: %s' % (receivingInterface or receivingSource,
                                                               PacketRelay.mdnsDescription(data[ipHeaderLength+8:])))
            except ValueError as e:
                self.logger.debug('mDNS parse failed on %s: %s' % (receivingInterface or receivingSource, str(e)))

        if getattr(self, 'mdnsDecoders', None) and (srcPort == PacketRelay.MDNS_MCAST_PORT or dstPort == PacketRelay.MDNS_MCAST_PORT):
            try:
                description = PacketRelay.mdnsProtocolDescription(data[ipHeaderLength+8:], self.mdnsDecoders)
                if description:
                    self.logger.info('mDNS received on %s: %s' % (receivingInterface or receivingSource, description))
            except ValueError as e:
                self.logger.debug('mDNS protocol decode failed on %s: %s' % (receivingInterface or receivingSource, str(e)))

        if receivingSource != 'remote' and self.isOwnUdpPacket(srcAddr, srcPort):
            self.metrics.packetDropped('own_udp_packet')
            return recentSsdpSearchSrc

        if self.debug and PacketRelay.isMulticast(dstAddr):
            if receivingSource == 'local_outgoing':
                self.logger.debug('Received outgoing packet on %s: %s' % (receivingInterface, PacketRelay.packetDescription(data)))
            else:
                self.logger.debug('Received packet on %s: %s' % (receivingSource, PacketRelay.packetDescription(data)))

        if receivingSource != 'remote' and not self.match(dstAddr, dstPort):
            self.metrics.packetDropped('unmatched_destination')
            return recentSsdpSearchSrc

        if self.remoteSockets() and not (receivingSource == 'remote' and self.noRemoteRelay) and srcAddr != self.ssdpUnicastAddr:
            packet = self.aes.encrypt(self.MAGIC + socket.inet_aton(addr) + data)
            for remoteConnection in self.remoteSockets():
                if remoteConnection == s:
                    continue
                try:
                    remoteConnection.sendall(struct.pack('!H', len(packet)) + packet)
                    self.metrics.packetRelayed('remote')
                    if self.debug:
                        self.logger.debug('Forwarded packet to remote received on %s [ttl %s]: %s' % (receivingInterface or receivingSource,
                                                                                                       ttl,
                                                                                                       PacketRelay.packetDescription(data)))

                    for remote in self.remoteAddrs:
                        if remote['socket'] == remoteConnection and remote['connecting']:
                            self.logger.info('REMOTE: Connection to %s established' % remote['addr'])
                            remote['connecting'] = False
                except socket.error as e:
                    if e.errno == errno.EAGAIN:
                        pass
                    else:
                        self.logger.info('REMOTE: Failed to connect to %s: %s' % (self.remoteAddr, str(e)))
                        self.metrics.packetTransmissionError('remote')
                        self.removeConnection(remoteConnection)
                        continue

        origSrcAddr = srcAddr
        origSrcPort = srcPort
        origDstAddr = dstAddr
        origDstPort = dstPort

        destMac = None

        if self.mdnsForceUnicast and dstAddr == PacketRelay.MDNS_MCAST_ADDR and dstPort == PacketRelay.MDNS_MCAST_PORT:
            data = PacketRelay.mdnsSetUnicastBit(data, ipHeaderLength)

        if self.ssdpUnicastAddr and dstAddr == PacketRelay.SSDP_MCAST_ADDR and dstPort == PacketRelay.SSDP_MCAST_PORT and (re.search(b'M-SEARCH', data) or re.search(b'NOTIFY', data)):
            recentSsdpSearchSrc = {'addr': srcAddr, 'port': srcPort}
            self.logger.info('Last SSDP search source: %s:%d' % (srcAddr, srcPort))
            srcAddr = self.ssdpUnicastAddr
            srcPort = PacketRelay.SSDP_UNICAST_PORT
            data = PacketRelay.modifyUdpPacket(data, ipHeaderLength, srcAddr=srcAddr, srcPort=srcPort)

        elif self.ssdpUnicastAddr and origDstAddr == self.ssdpUnicastAddr and origDstPort == PacketRelay.SSDP_UNICAST_PORT:
            if not recentSsdpSearchSrc:
                return recentSsdpSearchSrc

            dstAddr = recentSsdpSearchSrc['addr']
            dstPort = recentSsdpSearchSrc['port']
            self.logger.info('Received SSDP Unicast - received from %s:%d on %s:%d, need to relay to %s:%d' % (origSrcAddr, origSrcPort, origDstAddr, origDstPort, dstAddr, dstPort))
            data = PacketRelay.modifyUdpPacket(data, ipHeaderLength, dstAddr=dstAddr, dstPort=dstPort)

            try:
                destMac = binascii.unhexlify(PacketRelay.unicastIpToMac(dstAddr).replace(':', ''))
            except Exception as e:
                self.logger.info('DEBUG: exception while resolving mac of IP %s: %s' % (dstAddr, str(e)))
                return recentSsdpSearchSrc

            if not destMac:
                self.logger.info('DEBUG: could not resolve mac for %s' % dstAddr)
                return recentSsdpSearchSrc

        broadcastPacket = False
        if receivingSource != 'remote' and receivingInterface is None:
            for tx in self.transmitters:
                if (origDstAddr == tx['relay']['addr'] or origDstAddr == tx.get('broadcast')) and origDstPort == tx['relay']['port'] \
                        and self.onNetwork(addr, tx['addr'], tx['netmask']):
                    receivingInterface = tx['interface']
                    broadcastPacket = (origDstAddr == tx['broadcast'])

        for tx in self.transmitters:
            if receivingInterface == tx['interface']:
                continue

            transmit = True
            for net in self.ifFilter:
                (network, netmask) = '/' in net and net.split('/') or (net, '32')
                if self.onNetwork(srcAddr, network, self.cidrToNetmask(int(netmask))) and tx['interface'] not in self.ifFilter[net]:
                    transmit = False
                    break
            if not transmit:
                continue

            if srcAddr == self.ssdpUnicastAddr and not self.onNetwork(srcAddr, tx['addr'], tx['netmask']):
                continue

            if broadcastPacket:
                dstAddr = tx['broadcast']
                destMac = self.etherAddrs[PacketRelay.BROADCAST]
                origDstAddr = tx['broadcast']
                data = data[:16] + socket.inet_aton(tx['broadcast']) + data[20:]

            if (origDstAddr == tx['relay']['addr'] or origDstAddr == tx.get('broadcast')) and origDstPort == tx['relay']['port'] and (self.oneInterface or not self.onNetwork(addr, tx['addr'], tx['netmask'])):
                destMac = destMac if destMac else self.etherAddrs[dstAddr]

                if tx['interface'] in self.masquerade:
                    data = data[:12] + socket.inet_aton(tx['addr']) + data[16:]
                    srcAddr = tx['addr']
                asSrc = '' if srcAddr == origSrcAddr and srcPort == origSrcPort else ' (as %s:%s)' % (srcAddr, srcPort)
                self.logger.info('%s%s %s byte%s from %s:%s on %s [ttl %s] to %s:%s via %s/%s%s' % (tx['service'] and '[%s] ' % tx['service'] or '',
                                                                                                  tx['interface'] in self.masquerade and 'Masqueraded' or 'Relayed',
                                                                                                  len(data),
                                                                                                  len(data) != 1 and 's' or '',
                                                                                                  origSrcAddr,
                                                                                                  origSrcPort,
                                                                                                  receivingInterface or receivingSource,
                                                                                                  ttl,
                                                                                                  dstAddr,
                                                                                                  dstPort,
                                                                                                  tx['interface'],
                                                                                                  tx['addr'],
                                                                                                  asSrc))

                try:
                    if self.udp:
                        self.transmitUdpPacket(tx['socket'], ipHeaderLength, data)
                        transmitted = True
                    else:
                        transmitted = self.transmitPacket(tx['socket'], tx['mac'], destMac, ipHeaderLength, data)
                    if transmitted:
                        self.metrics.packetRelayed('local')
                except Exception as e:
                    if not self.udp and e.errno == errno.ENXIO:
                        try:
                            (ifname, mac, ip, netmask, broadcast) = self.getInterface(tx['interface'])
                            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
                            s.bind((ifname, 0))
                            tx['mac'] = mac
                            tx['netmask'] = netmask
                            tx['addr'] = ip
                            tx['socket'] = s
                            if self.transmitPacket(tx['socket'], tx['mac'], destMac, ipHeaderLength, data):
                                self.metrics.packetRelayed('local')
                        except Exception as e:
                            self.logger.info('Error sending packet: %s' % str(e))
                            self.metrics.packetTransmissionError('local')
                    else:
                        self.metrics.packetTransmissionError('local')

        return recentSsdpSearchSrc

    def loop(self):
        # Record where the most recent SSDP searches came from, to relay unicast answers
        # Note: ideally we'd be more clever and record multiple, but in practice
        #   recording the last one seems to be enough for a 'normal' home SSDP traffic
        #   (devices tend to retry SSDP queries multiple times anyway)
        recentSsdpSearchSrc = {}
        while self.running:
            if self.remoteAddrs:
                self.connectRemotes()

            additionalListeners = []
            if self.listenSock:
                additionalListeners.append(self.listenSock)
            additionalListeners.extend(self.remoteSockets())

            try:
                (inputready, _, _) = select.select(additionalListeners + self.receivers, [], [], 1)
            except KeyboardInterrupt:
                break
            if not self.running:
                break
            for s in inputready:
                if not self.running:
                    break
                if s == self.listenSock:
                    (remoteConnection, remoteAddr) = s.accept()
                    if not len(list(filter(lambda addr: PacketRelay.onNetwork(remoteAddr[0], addr[0], PacketRelay.cidrToNetmask(int(addr[1]))), self.listenAddr))):
                        self.logger.info('Refusing connection from %s - not in %s' % (remoteAddr[0], self.listenAddr))
                        remoteConnection.close()
                    else:
                        self.remoteConnections.append(remoteConnection)
                        self.metrics.setRemoteConnections(len(self.remoteSockets()))
                        self.logger.info('REMOTE: Accepted connection from %s' % remoteAddr[0])
                    continue
                else:
                    if s in self.remoteSockets():
                        s.setblocking(1)
                        try:
                            (data, _) = s.recvfrom(2, socket.MSG_WAITALL)
                        except socket.error as e:
                            self.logger.info('REMOTE: Connection closed (%s)' % str(e))
                            self.removeConnection(s)
                            continue

                        if not data:
                            s.close()
                            self.logger.info('REMOTE: Connection closed')
                            self.removeConnection(s)
                            continue

                        size = struct.unpack('!H', data)[0]
                        try:
                            (packet, _) = s.recvfrom(size, socket.MSG_WAITALL)
                        except socket.error as e:
                            self.logger.info('REMOTE: Connection closed (%s)' % str(e))
                            self.removeConnection(s)
                            continue

                        startCpu = time.process_time()
                        try:
                            packet = self.aes.decrypt(packet)

                            magic = packet[:len(self.MAGIC)]
                            addr = socket.inet_ntoa(packet[len(self.MAGIC):len(self.MAGIC)+self.IPV4LEN])
                            data = packet[len(self.MAGIC)+self.IPV4LEN:]

                            if magic != self.MAGIC:
                                self.logger.info('REMOTE: Garbage data received, closing connection.')
                                s.close()
                                self.remoteConnection(s)
                                continue

                            recentSsdpSearchSrc = self.processPacket(s, data, addr, 'remote', None, recentSsdpSearchSrc)
                        finally:
                            self.metrics.packetProcessingCpuSeconds('remote', time.process_time() - startCpu)

                    else:
                        receiverMetadata = self.receiverMetadata.get(s)
                        if receiverMetadata and receiverMetadata.get('kind') == 'udp':
                            startCpu = time.process_time()
                            try:
                                (data, addr) = self.receiveUdpPacket(s, receiverMetadata['addr'], receiverMetadata['port'])
                                recentSsdpSearchSrc = self.processPacket(s,
                                                                         data,
                                                                         addr,
                                                                         'local_udp',
                                                                         receiverMetadata.get('interface'),
                                                                         recentSsdpSearchSrc)
                            finally:
                                self.metrics.packetProcessingCpuSeconds('local_udp', time.process_time() - startCpu)
                        elif receiverMetadata and receiverMetadata.get('kind') == 'broadcast_raw':
                            startCpu = time.process_time()
                            try:
                                packet = self.receiveRawBoundPacket(s, receiverMetadata['addr'], receiverMetadata['port'])
                                if not packet:
                                    self.metrics.packetDropped('unmatched_destination')
                                    continue
                                (data, addr) = packet
                                recentSsdpSearchSrc = self.processPacket(s,
                                                                         data,
                                                                         addr,
                                                                         'local_raw',
                                                                         receiverMetadata['interface'],
                                                                         recentSsdpSearchSrc)
                            finally:
                                self.metrics.packetProcessingCpuSeconds('local_raw', time.process_time() - startCpu)
                        elif receiverMetadata and receiverMetadata.get('kind') == 'outgoing':
                            startCpu = time.process_time()
                            try:
                                packet = self.receiveOutgoingPacket(s)
                                if not packet:
                                    continue
                                (data, addr) = packet
                                recentSsdpSearchSrc = self.processPacket(s,
                                                                         data,
                                                                         addr,
                                                                         'local_outgoing',
                                                                         receiverMetadata['interface'],
                                                                         recentSsdpSearchSrc)
                            finally:
                                self.metrics.packetProcessingCpuSeconds('local_outgoing', time.process_time() - startCpu)
                        else:
                            startCpu = time.process_time()
                            try:
                                (data, addr) = s.recvfrom(10240)
                                addr = addr[0]
                                recentSsdpSearchSrc = self.processPacket(s, data, addr, 'local_raw', None, recentSsdpSearchSrc)
                            finally:
                                self.metrics.packetProcessingCpuSeconds('local_raw', time.process_time() - startCpu)

    def getInterface(self, interface):
        ifname = None

        # See if we got an interface name.
        if interface in self.nif.interfaces():
            ifname = interface

        # Maybe we got an network/netmask combination?
        elif re.match(r'\A\d+\.\d+\.\d+\.\d+\Z', interface):
            for i in self.nif.interfaces():
                addrs = self.nif.ifaddresses(i)
                if self.nif.AF_INET in addrs:
                    if self.nif.AF_INET in addrs and interface == addrs[self.nif.AF_INET][0]['addr']:
                        ifname = i
                        break

        # Or perhaps we got an IP address?
        elif re.match(r'\A\d+\.\d+\.\d+\.\d+/\d+\Z', interface):
            (network, netmask) = interface.split('/')
            netmask = '.'.join([str((0xffffffff << (32 - int(netmask)) >> i) & 0xff) for i in [24, 16, 8, 0]])

            for i in self.nif.interfaces():
                addrs = self.nif.ifaddresses(i)
                if self.nif.AF_INET in addrs:
                    if self.nif.AF_INET in addrs:
                        ip = addrs[self.nif.AF_INET][0]['addr']
                        if self.onNetwork(ip, network, netmask):
                            ifname = i
                            break

        if not ifname:
            raise IOError('Interface %s does not exist.' % interface)

        try:
            # Here we want to make sure that an interface has an
            # IPv4 address - but if we are running at boot time
            # it might be that we don't yet have an address assigned.
            #
            # --wait doesn't make sense in the situation where we
            # look for an IP# or net/mask combination, of course.
            while True:
                addrs = self.nif.ifaddresses(ifname)
                if self.nif.AF_INET in addrs:
                    break
                if not self.wait:
                    print('Interface %s does not have an IPv4 address assigned.' % ifname)
                    sys.exit(1)
                self.logger.info('Waiting for IPv4 address on %s' % ifname)
                time.sleep(1)

            ip = addrs[self.nif.AF_INET][0]['addr']
            netmask = addrs[self.nif.AF_INET][0]['netmask']

            ipLong = PacketRelay.ip2long(ip)
            netmaskLong = PacketRelay.ip2long(netmask)
            broadcastLong = ipLong | (~netmaskLong & 0xffffffff)
            broadcast = PacketRelay.long2ip(broadcastLong)

            # If we've been given a virtual interface like eth0:0 then
            # netifaces might not be able to detect its MAC address so
            # lets at least try the parent interface and see if we can
            # find a MAC address there.
            if self.nif.AF_LINK not in addrs and ifname.find(':') != -1:
                addrs = self.nif.ifaddresses(ifname[:ifname.find(':')])

            if self.nif.AF_LINK in addrs:
                mac = addrs[self.nif.AF_LINK][0]['addr']
            elif self.allowNonEther:
                mac = '00:00:00:00:00:00'
            else:
                print('Unable to detect MAC address for interface %s.' % ifname)
                sys.exit(1)

            # These functions all return a value in string format, but our
            # only use for a MAC address later is when we concoct a packet
            # to send, and at that point we need as binary data. Lets do
            # that conversion here.
            return (ifname, binascii.unhexlify(mac.replace(':', '')), ip, netmask, broadcast)
        except Exception as e:
            print('Error getting information about interface %s.' % ifname)
            print('Valid interfaces: %s' % ' '.join(self.nif.interfaces()))
            self.logger.info(str(e))
            sys.exit(1)

    @staticmethod
    def isMulticast(ip):
        """
        Is this IP address a multicast address?
        """
        ipLong = PacketRelay.ip2long(ip)
        return ipLong >= PacketRelay.ip2long(PacketRelay.MULTICAST_MIN) and ipLong <= PacketRelay.ip2long(PacketRelay.MULTICAST_MAX)

    @staticmethod
    def isBroadcast(ip):
        """
        Is this IP address a broadcast address?
        """
        return ip == PacketRelay.BROADCAST

    @staticmethod
    def ip2long(ip):
        """
        Given an IP address (or netmask) turn it into an unsigned long.
        """
        packedIP = socket.inet_aton(ip)
        return struct.unpack('!L', packedIP)[0]

    @staticmethod
    def long2ip(ip):
        """
        Given an unsigned long turn it into an IP address
        """
        return socket.inet_ntoa(struct.pack('!I', ip))

    @staticmethod
    def onNetwork(ip, network, netmask):
        """
        Given an IP address and a network/netmask tuple, work out
        if that IP address is on that network.
        """
        ipL = PacketRelay.ip2long(ip)
        networkL = PacketRelay.ip2long(network)
        netmaskL = PacketRelay.ip2long(netmask)
        return (ipL & netmaskL) == (networkL & netmaskL)

    @staticmethod
    def multicastIpToMac(addr):
        # Compute the MAC address that we will use to send
        # packets out to. Multicast MACs are derived from
        # the multicast IP address.
        multicastMac = 0x01005e000000
        multicastMac |= PacketRelay.ip2long(addr) & 0x7fffff
        return struct.pack('!Q', multicastMac)[2:]

    @staticmethod
    def broadcastIpToMac(addr):
        broadcastMac = 0xffffffffffff
        return struct.pack('!Q', broadcastMac)[2:]

    @staticmethod
    def cidrToNetmask(bits):
        return socket.inet_ntoa(struct.pack('!I', (1 << 32) - (1 << (32 - bits))))

def startK8sCheck(port, logger):
    import http.server

    class K8sCheck(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self.wfile.write(bytes('OK', 'utf-8'))

    webServer = http.server.HTTPServer(('0.0.0.0', port), K8sCheck)
    logger.info('Starting Kubernetes liveness/readiness server on port %d' % port)
    threading.Thread(target=webServer.serve_forever, daemon=True).start()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--interfaces', nargs='+', required=True,
                        help='Relay between these interfaces (minimum 2).')
    parser.add_argument('--noTransmitInterfaces', nargs='+',
                        help='Do not relay packets via these interfaces, listen only.')
    parser.add_argument('--ifFilter',
                        help='JSON file specifying which interface(s) a particular source IP can relay to.')
    parser.add_argument('--ssdpUnicastAddr',
                        help='IP address to listen to SSDP unicast replies, which will be'
                             ' relayed to the IP that sent the SSDP multicast query.')
    parser.add_argument('--oneInterface', action='store_true',
                        help='Slightly dangerous: only one interface exists, connected to two networks.')
    parser.add_argument('--relay', nargs='*',
                        help='Relay additional multicast address(es).')
    parser.add_argument('--noMDNS', action='store_true',
                        help='Do not relay mDNS packets.')
    parser.add_argument('--mdnsForceUnicast', action='store_true',
                        help='Force mDNS packets to have the UNICAST-RESPONSE bit set.')
    parser.add_argument('--noSSDP', action='store_true',
                        help='Do not relay SSDP packets.')
    parser.add_argument('--noSonosDiscovery', action='store_true',
                        help='Do not relay broadcast Sonos discovery packets.')
    parser.add_argument('--homebrewNetifaces', action='store_true',
                        help='Use self-contained netifaces-like package.')
    parser.add_argument('--ifNameStructLen', type=int, default=40,
                        help='Help the self-contained netifaces work out its ifName struct length.')
    parser.add_argument('--allowNonEther', action='store_true',
                        help='Allow non-ethernet interfaces to be configured.')
    parser.add_argument('--transmitUdp', action='store_true',
                        help='Transmit packets using UDP sockets instead of raw packet sockets.')
    parser.add_argument('--receiveUdp', action='store_true',
                        help='Receive multicast packets using UDP sockets instead of raw packet sockets.')
    parser.add_argument('--receiveLocalOutgoing', action='store_true',
                        help='Receive locally generated multicast packets using AF_PACKET sockets.')
    parser.add_argument('--mdnsInspect', action='store_true',
                        help='Inspect mDNS packets and log RFC DNS fields (QR, OPCODE, QNAME, QTYPE).')
    parser.add_argument('--mdnsDecode', dest='mdnsDecoders', nargs='+', action='append',
                        choices=list(mdns.decoder_names()) + ['all'], metavar='PROTOCOL',
                        help='Decode selected mDNS protocol(s), repeatable; available: %s.' % ', '.join(mdns.decoder_names()))
    parser.add_argument('--masquerade', nargs='+',
                        help='Masquerade outbound packets from these interface(s).')
    parser.add_argument('--wait', action='store_true',
                        help='Wait for IPv4 address assignment.')
    parser.add_argument('--ttl', type=int,
                        help='Set TTL on outbound packets.')
    parser.add_argument('--listen', nargs='+',
                        help='Listen for a remote connection from one or more remote addresses A.B.C.D.')
    parser.add_argument('--remote', nargs='+',
                        help='Relay packets to remote multicast-relay(s) on A.B.C.D.')
    parser.add_argument('--remotePort', type=int, default=1900,
                        help='Use this port to listen/connect to.')
    parser.add_argument('--remoteRetry', type=int, default=5,
                        help='If the remote connection is terminated, retry at least N seconds later.')
    parser.add_argument('--noRemoteRelay', action='store_true',
                        help='Only relay packets on local interfaces: don\'t relay packets out of --remote connected relays.')
    parser.add_argument('--aes',
                        help='Encryption key for the connection to the remote multicast-relay.')
    parser.add_argument('--k8sport', type=int,
                        help='Run k8s liveness/readiness server on the given port.')
    parser.add_argument('--metrics-port', type=int,
                        help='Expose Prometheus metrics on the given port.')
    parser.add_argument('--foreground', action='store_true',
                        help='Do not background.')
    parser.add_argument('--logfile',
                        help='Save logs to this file.')
    parser.add_argument('--verbose', action='store_true',
                        help='Enable verbose output.')
    parser.add_argument('--debug', action='store_true',
                        help='Log a tcpdump-like description of each received packet.')
    args = parser.parse_args()

    if len(args.interfaces) < 2 and not args.oneInterface and not args.listen and not args.remote:
        print('You should specify at least two interfaces to relay between')
        return 1

    if args.remote and args.listen:
        print('Relay role should be either --listen or --remote (or neither) but not both')
        return 1

    if args.ttl and (args.ttl < 0 or args.ttl > 255):
        print('Invalid TTL (must be between 1 and 255)')
        return 1

    if not args.foreground:
        pid = os.fork()
        if pid != 0:
            return 0
        os.setsid()
        os.close(sys.stdin.fileno())

    logger = Logger(args.foreground, args.logfile, args.verbose, args.debug)
    applyTimezone(logger)
    metrics = Metrics(args.metrics_port)
    if args.metrics_port is not None:
        logger.info('Starting Prometheus metrics server on port %d' % args.metrics_port)
        metrics.start()

    relays = set()
    if not args.noMDNS:
        relays.add(('%s:%d' % (PacketRelay.MDNS_MCAST_ADDR, PacketRelay.MDNS_MCAST_PORT), 'mDNS'))
    if not args.noSSDP:
        relays.add(('%s:%d' % (PacketRelay.SSDP_MCAST_ADDR, PacketRelay.SSDP_MCAST_PORT), 'SSDP'))
    if not args.noSonosDiscovery:
        relays.add(('%s:%d' % (PacketRelay.BROADCAST, 1900), 'Sonos Discovery'))
        relays.add(('%s:%d' % (PacketRelay.BROADCAST, 6969), 'Sonos Setup Discovery'))

    if args.ssdpUnicastAddr:
        relays.add(('%s:%d' % (args.ssdpUnicastAddr, PacketRelay.SSDP_UNICAST_PORT), 'SSDP Unicast'))

    if args.relay:
        for relay in args.relay:
            relays.add((relay, None))

    packetRelay = PacketRelay(interfaces           = args.interfaces,
                              noTransmitInterfaces = args.noTransmitInterfaces,
                              ifFilter             = args.ifFilter,
                              waitForIP            = args.wait,
                              ttl                  = args.ttl,
                              oneInterface         = args.oneInterface,
                              homebrewNetifaces    = args.homebrewNetifaces,
                              ifNameStructLen      = args.ifNameStructLen,
                              allowNonEther        = args.allowNonEther,
                              ssdpUnicastAddr      = args.ssdpUnicastAddr,
                              mdnsForceUnicast     = args.mdnsForceUnicast,
                              masquerade           = args.masquerade,
                              listen               = args.listen,
                              remote               = args.remote,
                              remotePort           = args.remotePort,
                              remoteRetry          = args.remoteRetry,
                              noRemoteRelay        = args.noRemoteRelay,
                              aes                  = args.aes,
                              debug                = args.debug,
                              udp                  = args.transmitUdp,
                              receiveUdp           = args.receiveUdp,
                              receiveLocalOutgoing = args.receiveLocalOutgoing,
                              mdnsInspect          = args.mdnsInspect,
                              logger               = logger,
                              metrics              = metrics,
                              mdnsDecoders         = args.mdnsDecoders)

    def stopHandler(signum, frame):
        logger.info('Received signal %d, stopping relay' % signum)
        packetRelay.stop()

    signal.signal(signal.SIGTERM, stopHandler)
    signal.signal(signal.SIGINT, stopHandler)

    for relay in relays:
        try:
            (addr, port) = relay[0].split(':')
            _ = PacketRelay.ip2long(addr)
            port = int(port)
        except (OSError, ValueError):
            errorMessage = '%s:%s: Expecting --relay A.B.C.D:P, where A.B.C.D is a multicast or broadcast IP address and P is a valid port number' % relay
            if args.foreground:
                print(errorMessage)
            else:
                logger.warning(errorMessage)
            return 1

        if PacketRelay.isMulticast(addr):
            relayType = 'multicast'
        elif PacketRelay.isBroadcast(addr):
            relayType = 'broadcast'
        elif args.ssdpUnicastAddr:
            relayType = 'unicast'
        else:
            errorMessage = 'IP address %s is neither a multicast nor a broadcast address' % addr
            if args.foreground:
                print(errorMessage)
            else:
                logger.warning(errorMessage)
            return 1

        if port < 0 or port > 65535:
            errorMessage = 'UDP port %s out of range' % port
            if args.foreground:
                print(errorMessage)
            else:
                logger.warning(errorMessage)
            return 1

        logger.info('Adding %s relay for %s:%s%s' % (relayType, addr, port, relay[1] and ' (%s)' % relay[1] or ''))
        packetRelay.addListener(addr, port, relay[1])

    packetRelay.setupOutgoingReceivers()

    if args.k8sport:
        startK8sCheck(args.k8sport, logger)

    packetRelay.loop()

if __name__ == '__main__':
    sys.exit(main())
