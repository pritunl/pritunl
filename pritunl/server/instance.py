from pritunl.server.instance_com import ServerInstanceCom
from pritunl.server.instance_link import ServerInstanceLink
from pritunl.server.bridge import add_interface, rem_interface

from pritunl.constants import *
from pritunl.exceptions import *
from pritunl.helpers import *
from pritunl import settings
from pritunl import logger
from pritunl import utils
from pritunl import mongo
from pritunl import event
from pritunl import messenger
from pritunl import organization
from pritunl import iptables
from pritunl import plugins
from pritunl import vxlan
from pritunl import database
from pritunl import system
from pritunl import firewall

import os
import signal
import time
import subprocess
import threading
import traceback
import re
import pymongo
import datetime
import pwd
import grp
import ipaddress

_instances = {}
_instances_lock = threading.Lock()

class ServerInstance(object):
    def __init__(self, server):
        self.server = server
        self.id = database.ObjectId()
        self.interrupt = False
        self.sock_interrupt = False
        self.startup_interrupt = False
        self.clean_exit = False
        self.interface = None
        self.interface_wg = None
        self.table = None
        self.tables_active = set()
        self.tables_via = None
        self.table_routes = []
        self.table_throw_routes = []
        self.table_lock = threading.Lock()
        self.advertise_args = None
        self.wg_started = False
        self.wg_private_key = None
        self.wg_public_key = None
        self.bridge_interface = None
        self.primary_user = None
        self.process = None
        self.vxlan = None
        self.iptables = iptables.Iptables(self.id, 'o')
        self.iptables_lock = threading.Lock()
        self.iptables_wg = iptables.Iptables(self.id, 'w')
        self.tun_nat = False
        self.server_links = []
        self.route_advertisements = set()
        self._temp_path = None
        self.ovpn_conf_path = None
        self.wg_private_key_path = None
        self.management_socket_path = utils.filter_path(os.path.join(
            settings.conf.var_run_path,
            MANAGEMENT_SOCKET_NAME % self.id,
        ))

    @cached_static_property
    def collection(cls):
        return mongo.get_collection('servers')

    @cached_static_property
    def user_collection(cls):
        return mongo.get_collection('users')

    @cached_static_property
    def routes_collection(cls):
        return mongo.get_collection('routes_reserve')

    def get_cursor_id(self):
        return messenger.get_cursor_id('servers')

    def is_interrupted(self):
        if _instances.get(self.server.id) != self:
            return True
        return self.sock_interrupt

    def publish(self, message, extra=None):
        extra = extra or {}
        extra.update({
            'server_id': self.server.id,
        })
        messenger.publish('servers', message, extra=extra)

    def subscribe(self, cursor_id=None):
        while True:
            if self.interrupt:
                return

            for msg in messenger.subscribe('servers',
                    cursor_id=cursor_id, timeout=60):
                if self.interrupt:
                    return

                cursor_id = msg['_id']
                if msg.get('server_id') == self.server.id:
                    yield msg

            time.sleep(0.1)

    def resources_acquire(self):
        if self.interface:
            raise TypeError('Server resource already acquired')

        _instances_lock.acquire()
        try:
            instance = _instances.get(self.server.id)
            if instance:
                logger.warning(
                    'Stopping duplicate instance, check date time sync',
                    'server',
                    server_id=self.server.id,
                    instance_id=instance.id,
                )

                try:
                    instance.stop_process()
                except:
                    logger.exception(
                        'Failed to stop duplicate instance', 'server',
                        server_id=self.server.id,
                        instance_id=instance.id,
                    )

                time.sleep(5)

            _instances[self.server.id] = self
        finally:
            _instances_lock.release()

        self.interface = utils.interface_acquire(self.server.adapter_type)
        if self.server.wg:
            self.interface_wg = utils.interface_acquire('wg')
        self.table = utils.interface_acquire('table')

    def resources_release(self):
        interface = self.interface
        if interface:
            utils.interface_release(self.server.adapter_type, interface)
            self.interface = None
        interface_wg = self.interface_wg
        if interface_wg:
            utils.interface_release('wg', interface_wg)
            self.interface_wg = None
        table = self.table
        if table:
            utils.interface_release('table', table)
            self.table = None

        _instances_lock.acquire()
        try:
            if _instances.get(self.server.id) == self:
                _instances.pop(self.server.id)
        finally:
            _instances_lock.release()

    def tables_add(self, vxlan_addr, vxlan_addr6, network):
        if not self.vxlan:
            return

        if not settings.vpn.route_tables:
            if self.tables_active:
                self.tables_clear()
            return

        if ':' in network:
            if not vxlan_addr6 or vxlan_addr6 == self.vxlan.vxlan_addr6:
                return
        else:
            if not vxlan_addr or vxlan_addr == self.vxlan.vxlan_addr:
                return

        self.table_lock.acquire()
        try:
            if not self.tables_active:
                self._tables_clear()

            if network in self.tables_active and \
                    self.tables_via == (vxlan_addr, vxlan_addr6):
                return

            if network not in self.tables_active:
                if ':' in network:
                    utils.Process(
                        ['ip', '-6', 'rule', 'add', 'table', self.table,
                            'from', network],
                    ).run(5)
                else:
                    utils.Process(
                        ['ip', 'rule', 'add', 'table', self.table,
                            'from', network],
                    ).run(5)
                self.tables_active.add(network)

            if settings.vpn.route_table_throws:
                for route in self.table_throw_routes:
                    if ':' in route:
                        utils.Process(
                            ['ip', '-6', 'route', 'replace', 'table',
                                self.table, 'throw', route],
                            ignore_states=['File exists'],
                        ).run(5)
                    else:
                        utils.Process(
                            ['ip', 'route', 'replace', 'table', self.table,
                                'throw', route],
                            ignore_states=['File exists'],
                        ).run(5)

            for route in self.table_routes:
                if ':' in route:
                    if not vxlan_addr6:
                        continue
                    utils.Process(
                        ['ip', '-6', 'route', 'replace', 'table', self.table,
                            route, 'via', vxlan_addr6],
                        ignore_states=['File exists'],
                    ).run(5)
                else:
                    if not vxlan_addr:
                        continue
                    utils.Process(
                        ['ip', 'route', 'replace', 'table', self.table,
                            route, 'via', vxlan_addr],
                        ignore_states=['File exists'],
                    ).run(5)

            self.tables_via = (vxlan_addr, vxlan_addr6)
        except:
            logger.exception('Failed to add table rule', 'server',
                server_id=self.server.id,
                instance_id=self.id,
                vxlan_addr=vxlan_addr,
                vxlan_addr6=vxlan_addr6,
                network=network,
            )
        finally:
            self.table_lock.release()

    def tables_del(self, network):
        self.table_lock.acquire()
        try:
            for i in range(3):
                if ':' in network:
                    proc = utils.Process(
                        ['ip', '-6', 'rule', 'del', 'from', network,
                            'table', self.table],
                        ignore_states=['No such file'],
                    )
                else:
                    proc = utils.Process(
                        ['ip', 'rule', 'del', 'from', network,
                            'table', self.table],
                        ignore_states=['No such file'],
                    )

                proc.run(5)
                if proc.return_code() != 0:
                    break
            try:
                self.tables_active.remove(network)
            except KeyError:
                pass
        finally:
            self.table_lock.release()

    def _tables_clear(self, networks=None):
        clear_networks = self.tables_active.copy()
        clear_networks.add(self.server.network)
        if self.server.ipv6:
            clear_networks.add(self.server.network6)
        if self.server.wg:
            clear_networks.add(self.server.network_wg)
            if self.server.ipv6:
                clear_networks.add(self.server.network6_wg)

        if networks:
            for network in networks:
                clear_networks.add(network)

        for network in clear_networks:
            try:
                for i in range(3):
                    if ':' in network:
                        proc = utils.Process(
                            ['ip', '-6', 'rule', 'del', 'from', network],
                            ignore_states=['No such file'],
                        )
                    else:
                        proc = utils.Process(
                            ['ip', 'rule', 'del', 'from', network],
                            ignore_states=['No such file'],
                        )

                    proc.run(5)
                    if proc.return_code() != 0:
                        break
            except:
                pass

        try:
            utils.Process(
                ['ip', 'route', 'flush', 'table', self.table],
                ignore_states=['does not exist'],
            ).run(5)
        except:
            pass

        try:
            utils.Process(
                ['ip', '-6', 'route', 'flush', 'table', self.table],
                ignore_states=['does not exist'],
            ).run(5)
        except:
            pass

        self.tables_active = set()
        self.tables_via = None

    def tables_clear(self, networks=None):
        self.table_lock.acquire()
        try:
            self._tables_clear(networks=networks)
        finally:
            self.table_lock.release()

    def generate_ovpn_conf(self):
        if not self.server.primary_organization or \
                not self.server.primary_user:
            self.server.create_primary_user()

        if self.server.primary_organization not in self.server.organizations:
            self.server.remove_primary_user()
            self.server.create_primary_user()

        primary_org = organization.get_by_id(
            self.server.primary_organization)
        if not primary_org:
            self.server.create_primary_user()
            primary_org = organization.get_by_id(
                id=self.server.primary_organization)

        self.primary_user = primary_org.get_user(self.server.primary_user)
        if not self.primary_user:
            self.server.create_primary_user()
            primary_org = organization.get_by_id(
                id=self.server.primary_organization)
            self.primary_user = primary_org.get_user(
                self.server.primary_user)

        gateway = utils.get_network_gateway(self.server.network)
        gateway6 = utils.get_network_gateway(self.server.network6)

        push = ''
        routes = []
        for route in self.server.get_routes(include_default=False,
                include_dns_routes=self.server.block_outside_dns):
            network = route['network']

            routes.append(route['network'])
            if route['virtual_network'] and not route.get('wg_network'):
                continue

            metric = route.get('metric')
            if metric:
                metric = int(metric)
                if ':' in network:
                    metric_def = ' %s %s' % (gateway6, metric)
                else:
                    metric_def = ' vpn_gateway %s' % metric
                metric = ' %s' % metric
            else:
                metric_def = ''
                metric = ''

            netmap = route.get('nat_netmap')
            if netmap:
                network = netmap
            network = str(ipaddress.ip_interface(network))

            if route['net_gateway']:
                if ':' in network:
                    push += 'push "route-ipv6 %s net_gateway%s"\n' % (
                        network, metric)
                else:
                    push += 'push "route %s %s net_gateway%s"\n' % (
                        utils.parse_network(network) + (metric,))
            elif not route.get('network_link'):
                if ':' in network:
                    push += 'push "route-ipv6 %s%s"\n' % (
                        network, metric_def)
                else:
                    push += 'push "route %s %s%s"\n' % (
                        utils.parse_network(network) + (metric_def,))
            else:
                if ':' in network:
                    push += 'route-ipv6 %s %s%s\n' % (
                        network, gateway6, metric)
                else:
                    push += 'route %s %s %s%s\n' % (
                        utils.parse_network(network) + (gateway, metric))

        for link_svr in self.server.iter_links():
            if self.server.id < link_svr.id:
                for route in link_svr.get_routes(include_default=False,
                        include_dns_routes=False):
                    network = route['network']
                    metric = route.get('metric')
                    if metric:
                        metric = ' %s' % int(metric)
                    else:
                        metric = ''

                    if route['net_gateway']:
                        continue

                    netmap = route.get('nat_netmap')
                    if netmap:
                        network = netmap
                    network = str(ipaddress.ip_interface(network))

                    if ':' in network:
                        push += 'route-ipv6 %s %s%s\n' % (
                            network, gateway6, metric)
                    else:
                        push += 'route %s %s %s%s\n' % (
                            utils.parse_network(network) +
                            (gateway, metric)
                        )

        if self.vxlan:
            push += 'push "route %s %s"\n' % utils.parse_network(
                self.vxlan.vxlan_net)
            if self.server.ipv6:
                push += 'push "route-ipv6 %s"\n' % ipaddress.ip_interface(
                    self.vxlan.vxlan_net6)

        if self.server.network_mode == BRIDGE:
            host_int_data = self.host_interface_data
            host_address = host_int_data['address']
            host_netmask = host_int_data['netmask']

            server_line = 'server-bridge %s %s %s %s' % (
                ipaddress.ip_address(host_address),
                ipaddress.ip_address(host_netmask),
                ipaddress.ip_address(self.server.network_start),
                ipaddress.ip_address(self.server.network_end),
            )
        else:
            server_line = 'server %s %s' % utils.parse_network(
                self.server.network)

            if self.server.ipv6:
                server_line += '\nserver-ipv6 %s' % ipaddress.ip_interface(
                    self.server.network6)

        if self.server.protocol == 'tcp':
            if (self.server.ipv6 or settings.vpn.ipv6) and \
                    not self.server.bind_address:
                protocol = 'tcp6-server'
            else:
                protocol = 'tcp-server'
        elif self.server.protocol == 'udp':
            if (self.server.ipv6 or settings.vpn.ipv6) and \
                    not self.server.bind_address:
                protocol = 'udp6'
            else:
                protocol = 'udp'
        else:
            raise ValueError('Unknown protocol')

        ovpn_comp = utils.check_openvpn_ver()
        if ovpn_comp >= 1:
            if self.server.ovpn_dco:
                server_ciphers = SERVER_CIPHERS_DCO
            else:
                server_ciphers = SERVER_CIPHERS
            server_conf_template = OVPN_INLINE_SERVER_CONF
        else:
            server_ciphers = SERVER_CIPHERS_OLD
            server_conf_template = OVPN_INLINE_SERVER_CONF_OLD

        server_conf = server_conf_template % (
            int(self.server.port),
            protocol,
            utils.filter_interface(self.interface),
            server_line,
            self.management_socket_path,
            int(self.server.max_clients),
            int(self.server.ping_interval),
            int(self.server.ping_timeout + 20),
            server_ciphers[self.server.cipher],
            HASHES[self.server.hash],
            6 if self.server.debug else 2,
            10 if self.server.debug else 4,
        )

        unix_user = 'nobody'
        unix_group = 'nobody'
        drop_permissions = False
        if settings.vpn.drop_permissions:
            try:
                pwd.getpwnam(unix_user)
                grp.getgrnam(unix_group)
                drop_permissions = True
            except KeyError:
                try:
                    unix_user = 'nobody'
                    unix_group = 'nogroup'
                    pwd.getpwnam(unix_user)
                    grp.getgrnam(unix_group)
                    drop_permissions = True
                except KeyError:
                    pass

        if drop_permissions:
            server_conf += 'user %s\ngroup %s\npersist-key\n' % (
                unix_user, unix_group)

        if self.server.bind_address:
            server_conf += 'local %s\n' % ipaddress.ip_address(
                self.server.bind_address)

        if self.server.inter_client:
            server_conf += 'client-to-client\n'

        if self.server.multi_device:
            server_conf += 'duplicate-cn\n'

        if self.server.protocol == 'udp':
            server_conf += 'replay-window %d\n' % int(
                settings.vpn.replay_window)

        if settings.vpn.max_routes_per_client:
            server_conf += 'max-routes-per-client %d\n' % \
                int(settings.vpn.max_routes_per_client)

        if self.server.tun_mtu:
            server_conf += 'tun-mtu %d\n' % int(self.server.tun_mtu)

        if self.server.mss_fix:
            server_conf += 'mssfix %d\n' % int(self.server.mss_fix)

        if self.server.fragment:
            server_conf += 'fragment %d\n' % int(self.server.fragment)

        if self.server.multihome:
            server_conf += 'multihome\n'

        if settings.vpn.ncp_disable:
            server_conf += 'ncp-disable\n'

        if settings.vpn.fast_io:
            server_conf += 'ignore-unknown-option fast-io\n'
            server_conf += 'fast-io\n'

        server_conf += 'ignore-unknown-option allow-compression\n'
        server_conf += 'allow-compression no\n'
        if ovpn_comp >= 2:
            server_conf += 'compress migrate\n'
        else:
            server_conf += 'comp-lzo no\npush "comp-lzo no"\n'

        if push:
            server_conf += push

        if self.server.debug:
            self.server.output.push_message('Server conf:')
            for conf_line in server_conf.split('\n'):
                if conf_line:
                    self.server.output.push_message('  ' + conf_line)

        if settings.local.sub_plan and \
                'enterprise' in settings.local.sub_plan:
            returns = plugins.caller(
                'server_config',
                host_id=settings.local.host_id,
                host_name=settings.local.host.name,
                server_id=self.server.id,
                server_name=self.server.name,
                wg=self.server.wg,
                port=self.server.port,
                port_wg=self.server.port_wg,
                protocol=self.server.protocol,
                ipv6=self.server.ipv6,
                ipv6_firewall=self.server.ipv6_firewall,
                network=self.server.network,
                network6=self.server.network6,
                network_wg=self.server.network_wg,
                network6_wg=self.server.network6_wg,
                network_mode=self.server.network_mode,
                network_start=self.server.network_start,
                network_stop=self.server.network_end,
                restrict_routes=self.server.restrict_routes,
                bind_address=self.server.bind_address,
                onc_hostname=None,
                dh_param_bits=self.server.dh_param_bits,
                multi_device=self.server.multi_device,
                dns_servers=self.server.dns_servers,
                search_domain=self.server.search_domain,
                otp_auth=self.server.otp_auth,
                cipher=self.server.cipher,
                hash=self.server.hash,
                inter_client=self.server.inter_client,
                ping_interval=self.server.ping_interval,
                ping_timeout=self.server.ping_timeout,
                ping_interval_wg=self.server.ping_interval_wg,
                ping_timeout_wg=self.server.ping_timeout_wg,
                link_ping_interval=self.server.link_ping_interval,
                link_ping_timeout=self.server.link_ping_timeout,
                max_clients=self.server.max_clients,
                replica_count=self.server.replica_count,
                dns_mapping=self.server.dns_mapping,
                debug=self.server.debug,
                interface=self.interface,
                interface_wg=self.interface_wg,
                bridge_interface=self.bridge_interface,
                vxlan=self.vxlan,
                routes=routes,
            )

            if returns:
                for return_val in returns:
                    if not return_val:
                        continue
                    server_conf += return_val.strip() + '\n'

        self.server.generate_ca_cert()
        self.server.commit('ca_certificate')

        server_conf += '<ca>\n%s\n</ca>\n' % utils.filter_pem(
            self.server.ca_certificate)

        if self.server.tls_auth:
            tls_mode = settings.vpn.tls_mode
            if tls_mode not in ('tls-auth', 'tls-crypt'):
                raise ValueError('Unknown tls mode')
            server_conf += \
                'key-direction 0\n<%s>\n%s\n</%s>\n' % (
                    tls_mode, utils.filter_pem(self.server.tls_auth_key),
                    tls_mode)

        server_conf += '<cert>\n%s\n</cert>\n' % utils.filter_pem(
            utils.get_cert_block(self.primary_user.certificate))
        server_conf += '<key>\n%s\n</key>\n' % utils.filter_pem(
            self.primary_user.private_key)
        server_conf += '<dh>\n%s\n</dh>\n' % utils.filter_pem(
            self.server.dh_params)

        with open(self.ovpn_conf_path, 'w') as ovpn_conf:
            if drop_permissions:
                os.chown(
                    self.ovpn_conf_path,
                    pwd.getpwnam(unix_user)[2],
                    grp.getgrnam(unix_group)[2],
                )
            os.chmod(self.ovpn_conf_path, 0o600)
            ovpn_conf.write(server_conf)

    def enable_ip_forwarding(self):
        system.sysctl_upsert('net.ipv4.ip_forward', '1')

        if self.server.ipv6:
            keys = []
            output = utils.check_output_logged(['sysctl', 'net.ipv6.conf'])

            for line in output.split('\n'):
                if '.accept_ra =' in line:
                    keys.append(line.split('=')[0].strip())

            for key in keys:
                system.sysctl_upsert(key, '2', required=False)
            system.sysctl_upsert(
                'net.ipv6.conf.all.forwarding', '1', required=False)

    def bridge_start(self):
        if self.server.network_mode != BRIDGE:
            return

        try:
            self.bridge_interface, self.host_interface_data = add_interface(
                self.server.network,
                self.interface,
            )
        except BridgeLookupError:
            self.server.output.push_message(
                'ERROR Failed to find bridged network interface')
            raise

    def bridge_up(self):
        if self.server.network_mode != BRIDGE:
            return

        time.sleep(1)

        try:
            utils.check_output_logged([
                'ip',
                'link',
                'set',
                'up',
                self.interface,
            ])
        except BridgeLookupError:
            time.sleep(1)

            try:
                utils.check_output_logged([
                    'ip',
                    'link',
                    'set',
                    'up',
                    self.interface,
                ])
            except BridgeLookupError:
                self.server.output.push_message(
                    'ERROR Failed to bring up bridge interface')
                raise

    def bridge_stop(self):
        if self.server.network_mode != BRIDGE:
            return

        rem_interface(self.server.network, self.interface)

    def generate_iptables_rules(self):
        from pritunl.server.utils import iter_servers

        server_addr = utils.get_network_gateway(self.server.network)
        server_addr6 = utils.get_network_gateway(self.server.network6)
        ipv6_firewall = self.server.ipv6_firewall and \
            settings.local.host.routed_subnet6

        self.iptables.id = self.server.id
        self.iptables.ipv6 = self.server.ipv6
        self.iptables.server_addr = server_addr
        self.iptables.server_addr6 = server_addr6
        self.iptables.virt_interface = self.interface
        self.iptables.virt_network = self.server.network
        self.iptables.virt_network6 = self.server.network6
        self.iptables.ipv6_firewall = ipv6_firewall
        self.iptables.inter_client = self.server.inter_client
        self.iptables.restrict_routes = self.server.restrict_routes

        if self.server.wg:
            self.iptables_wg.add_route(self.server.network_wg)
            self.iptables_wg.add_route(self.server.network6_wg)

        try:
            routes_output = utils.check_output_logged(['route', '-n'])
        except subprocess.CalledProcessError:
            logger.exception('Failed to get IP routes', 'server',
                server_id=self.server.id,
            )
            raise

        routes = []
        default_interface = None
        for line in routes_output.splitlines():
            line_split = line.split()
            if len(line_split) < 8 or not re.match(IP_REGEX, line_split[0]):
                continue
            if line_split[0] not in routes:
                if line_split[0] == '0.0.0.0':
                    if default_interface:
                        continue
                    default_interface = line_split[7]

                routes.append((
                    ipaddress.ip_network('%s/%s' % (line_split[0],
                        utils.subnet_to_cidr(line_split[2])), strict=False),
                    line_split[7]
                ))
        routes.reverse()

        if not default_interface:
            raise IptablesError('Failed to find default network interface')

        routes6 = []
        default_interface6 = None
        default_interface6_alt = None
        if self.server.ipv6:
            try:
                routes_output = utils.check_output_logged(
                    ['route', '-n', '-A', 'inet6'])
            except subprocess.CalledProcessError:
                logger.exception('Failed to get IPv6 routes', 'server',
                    server_id=self.server.id,
                )
                raise

            for line in routes_output.splitlines():
                line_split = line.split()

                if len(line_split) < 7:
                    continue

                try:
                    route_network = ipaddress.IPv6Network(line_split[0])
                except (ipaddress.AddressValueError, ValueError):
                    continue

                if line_split[0] == '::/0':
                    if default_interface6 or line_split[6] == 'lo':
                        continue
                    default_interface6 = line_split[6]

                if line_split[0] == 'ff00::/8':
                    if default_interface6_alt or line_split[6] == 'lo':
                        continue
                    default_interface6_alt = line_split[6]

                routes6.append((
                    route_network,
                    line_split[6],
                ))

            default_interface6 = default_interface6 or default_interface6_alt
            if not default_interface6:
                raise IptablesError(
                    'Failed to find default IPv6 network interface')
        routes6.reverse()

        vpn_networks = []
        for svr in iter_servers(fields=(
                'id', 'wg', 'network', 'network_wg', 'network_start',
                'network_end', 'network_lock', 'ipv6')):
            if svr.id == self.server.id or not svr.network:
                continue

            svr_networks = [svr.network]
            if svr.ipv6:
                svr_networks.append(svr.network6)
            if svr.wg and svr.network_wg:
                svr_networks.append(svr.network_wg)
                if svr.ipv6:
                    svr_networks.append(svr.network6_wg)

            for svr_network in svr_networks:
                vpn_networks.append(ipaddress.ip_network(
                    svr_network, strict=False))

        table_routes = []
        table_throw_routes = []
        for route in self.server.get_routes(
                    include_hidden=True,
                    include_server_links=True,
                    include_default=True,
                    include_dns_routes=True,
                ):
            if route['virtual_network'] or route['link_virtual_network']:
                self.iptables.add_nat_network(route['network'])

            if route['virtual_network']:
                continue

            network = route['network']
            is6 = ':' in network
            network_obj = ipaddress.ip_network(network, strict=False)

            if route['net_gateway']:
                self.iptables.add_deny_route(
                    network,
                )
                continue

            interface = route['nat_interface']
            if is6:
                if not interface:
                    for route_net, route_intf in routes6:
                        if network_obj.subnet_of(route_net):
                            interface = route_intf
                            break

                    if not interface:
                        logger.info(
                            'Failed to find interface for local ' + \
                                'IPv6 network route, using default route',
                                'server',
                            server_id=self.server.id,
                            network=network,
                        )
                        interface = default_interface6
            else:
                if not interface:
                    for route_net, route_intf in routes:
                        if network_obj.subnet_of(route_net):
                            interface = route_intf
                            break

                    if not interface:
                        logger.info(
                            'Failed to find interface for local ' + \
                                'network route, using default route',
                                'server',
                            server_id=self.server.id,
                            network=network,
                        )
                        interface = default_interface

            nat = route['nat']
            if network == '::/0' and self.server.ipv6 and \
                    settings.local.host.routed_subnet6:
                nat = False

            if nat and route['nat_netmap']:
                self.iptables.add_netmap(network, route['nat_netmap'])
                self.iptables.add_route(
                    route['nat_netmap'],
                    nat=False,
                )

            if route['server_link'] or route['network_link']:
                table_throw_routes.append(network)
            elif not nat:
                if network_obj in vpn_networks:
                    table_throw_routes.append(network)
                else:
                    table_routes.append(network)
                    for vpn_net_obj in vpn_networks:
                        if vpn_net_obj.version != network_obj.version:
                            continue
                        if vpn_net_obj.subnet_of(network_obj):
                            table_throw_routes.append(str(vpn_net_obj))

            nat_interface = route['nat_interface']
            if network == '0.0.0.0/0' or network == '::/0':
                nat_interface = interface

            self.iptables.add_route(
                network,
                nat=nat,
                nat_interface=nat_interface,
            )

        table_throw_routes.append(self.server.network)
        if self.server.ipv6:
            table_throw_routes.append(self.server.network6)
        if self.server.wg:
            table_throw_routes.append(self.server.network_wg)
            if self.server.ipv6:
                table_throw_routes.append(self.server.network6_wg)

        if self.vxlan:
            self.iptables.add_route(self.vxlan.vxlan_net)
            table_throw_routes.append(self.vxlan.vxlan_net)
            if self.server.ipv6:
                self.iptables.add_route(self.vxlan.vxlan_net6)
                table_throw_routes.append(self.vxlan.vxlan_net6)

        self.table_routes = table_routes
        self.table_throw_routes = table_throw_routes

        self.iptables.generate()

    def generate_iptables_rules_wg(self):
        server_addr = utils.get_network_gateway(self.server.network_wg)
        server_addr6 = utils.get_network_gateway(self.server.network6_wg)
        ipv6_firewall = self.server.ipv6_firewall and \
            settings.local.host.routed_subnet6

        self.iptables_wg.id = self.server.id
        self.iptables_wg.ipv6 = self.server.ipv6
        self.iptables_wg.server_addr = server_addr
        self.iptables_wg.server_addr6 = server_addr6
        self.iptables_wg.virt_interface = self.interface_wg
        self.iptables_wg.virt_network = self.server.network_wg
        self.iptables_wg.virt_network6 = self.server.network6_wg
        self.iptables_wg.ipv6_firewall = ipv6_firewall
        self.iptables_wg.inter_client = self.server.inter_client
        self.iptables_wg.restrict_routes = self.server.restrict_routes

        self.iptables_wg.add_route(self.server.network)
        self.iptables_wg.add_route(self.server.network6)

        try:
            routes_output = utils.check_output_logged(['route', '-n'])
        except subprocess.CalledProcessError:
            logger.exception('Failed to get IP routes', 'server',
                server_id=self.server.id,
            )
            raise

        routes = []
        default_interface = None
        for line in routes_output.splitlines():
            line_split = line.split()
            if len(line_split) < 8 or not re.match(IP_REGEX, line_split[0]):
                continue
            if line_split[0] not in routes:
                if line_split[0] == '0.0.0.0':
                    if default_interface:
                        continue
                    default_interface = line_split[7]

                routes.append((
                    ipaddress.ip_network('%s/%s' % (line_split[0],
                        utils.subnet_to_cidr(line_split[2])), strict=False),
                    line_split[7]
                ))
        routes.reverse()

        if not default_interface:
            raise IptablesError('Failed to find default network interface')

        routes6 = []
        default_interface6 = None
        default_interface6_alt = None
        if self.server.ipv6:
            try:
                routes_output = utils.check_output_logged(
                    ['route', '-n', '-A', 'inet6'])
            except subprocess.CalledProcessError:
                logger.exception('Failed to get IPv6 routes', 'server',
                    server_id=self.server.id,
                )
                raise

            for line in routes_output.splitlines():
                line_split = line.split()

                if len(line_split) < 7:
                    continue

                try:
                    route_network = ipaddress.IPv6Network(line_split[0])
                except (ipaddress.AddressValueError, ValueError):
                    continue

                if line_split[0] == '::/0':
                    if default_interface6 or line_split[6] == 'lo':
                        continue
                    default_interface6 = line_split[6]

                if line_split[0] == 'ff00::/8':
                    if default_interface6_alt or line_split[6] == 'lo':
                        continue
                    default_interface6_alt = line_split[6]

                routes6.append((
                    route_network,
                    line_split[6],
                ))

            default_interface6 = default_interface6 or default_interface6_alt
            if not default_interface6:
                raise IptablesError(
                    'Failed to find default IPv6 network interface')
        routes6.reverse()

        for route in self.server.get_routes(
            include_hidden=True,
            include_server_links=True,
            include_default=True,
            include_dns_routes=True,
        ):
            if route['virtual_network']:
                continue

            network = route['network']
            is6 = ':' in network
            network_obj = ipaddress.ip_network(network, strict=False)

            if route['net_gateway']:
                self.iptables_wg.add_deny_route(
                    network,
                )
                continue

            interface = route['nat_interface']
            if is6:
                if not interface:
                    for route_net, route_intf in routes6:
                        if network_obj.subnet_of(route_net):
                            interface = route_intf
                            break

                    if not interface:
                        logger.info(
                            'Failed to find interface for local ' + \
                            'IPv6 network route, using default route',
                            'server',
                            server_id=self.server.id,
                            network=network,
                        )
                        interface = default_interface6
            else:
                if not interface:
                    for route_net, route_intf in routes:
                        if network_obj.subnet_of(route_net):
                            interface = route_intf
                            break

                    if not interface:
                        logger.info(
                            'Failed to find interface for local ' + \
                            'network route, using default route',
                            'server',
                            server_id=self.server.id,
                            network=network,
                        )
                        interface = default_interface

            nat = route['nat']
            if network == '::/0' and self.server.ipv6 and \
                settings.local.host.routed_subnet6:
                nat = False

            if nat and route['nat_netmap']:
                self.iptables_wg.add_netmap(network, route['nat_netmap'])
                self.iptables_wg.add_route(
                    route['nat_netmap'],
                    nat=False,
                )

            nat_interface = route['nat_interface']
            if network == '0.0.0.0/0' or network == '::/0':
                nat_interface = interface

            self.iptables_wg.add_route(
                network,
                nat=nat,
                nat_interface=nat_interface,
            )

        if self.vxlan:
            self.iptables_wg.add_route(self.vxlan.vxlan_net)
            if self.server.ipv6:
                self.iptables_wg.add_route(self.vxlan.vxlan_net6)

        self.iptables_wg.generate()

    def enable_iptables_tun_nat(self):
        self.iptables_lock.acquire()
        try:
            if self.tun_nat:
                return
            self.tun_nat = True

            rule = [
                'POSTROUTING',
                '-t', 'nat',
                '-o', self.interface,
                '-j', 'MASQUERADE',
            ]
            self.iptables.add_rule(rule)
            if self.server.ipv6:
                self.iptables.add_rule6(rule)

            if self.server.wg:
                rule = [
                    'POSTROUTING',
                    '-t', 'nat',
                    '-o', self.interface_wg,
                    '-j', 'MASQUERADE',
                ]
                self.iptables_wg.add_rule(rule)
                if self.server.ipv6:
                    self.iptables_wg.add_rule6(rule)
        finally:
            self.iptables_lock.release()

    def stop_process(self):
        self.sock_interrupt = True

        for instance_link in self.server_links:
            instance_link.stop()

        if self.process:
            terminated = utils.stop_process(self.process)
        else:
            terminated = True

        if not terminated:
            logger.error('Failed to stop server process', 'server',
                server_id=self.server.id,
                instance_id=self.id,
            )
            return False

        return terminated

    def openvpn_start(self):
        try:
            return subprocess.Popen(['openvpn', self.ovpn_conf_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            logger.exception('Failed to start ovpn process', 'server',
                server_id=self.server.id,
            )
            self.server.output.push_message(traceback.format_exc())
            raise

    def interrupter_sleep(self, length):
        if check_global_interrupt() or self.interrupt:
            return True
        while True:
            sleep = min(0.5, length)
            time.sleep(sleep)
            length -= sleep
            if check_global_interrupt() or self.interrupt:
                return True
            elif length <= 0:
                return False

    @interrupter
    def _openvpn_stdout(self):
        while True:
            line = self.process.stdout.readline()
            if not line:
                if self.process.poll() is not None or self.is_interrupted():
                    return
                time.sleep(0.05)
                continue

            yield

            try:
                self.server.output.push_output(line.decode())
            except:
                logger.exception('Failed to push vpn output', 'server',
                    server_id=self.server.id,
                )

            yield

    @interrupter
    def _openvpn_stderr(self):
        while True:
            line = self.process.stderr.readline()
            if not line:
                if self.process.poll() is not None or self.is_interrupted():
                    return
                time.sleep(0.05)
                continue

            yield

            try:
                self.server.output.push_output(line.decode())
            except:
                logger.exception('Failed to push vpn output', 'server',
                    server_id=self.server.id,
                )

            yield

    def openvpn_output(self):
        thread = threading.Thread(name="InstanceOvpnStdout",
            target=self._openvpn_stdout)
        thread.daemon = True
        thread.start()

        thread = threading.Thread(name="InstanceOvpnStderr",
            target=self._openvpn_stderr)
        thread.daemon = True
        thread.start()

    @interrupter
    def _sub_thread(self, cursor_id):
        try:
            for msg in self.subscribe(cursor_id=cursor_id):
                yield

                if self.interrupt:
                    return
                message = msg['message']

                try:
                    if message == 'stop':
                        if self.stop_process():
                            self.clean_exit = True
                    elif message == 'rebalance':
                        if settings.local.host.availability_group != \
                                msg['availability_group']:
                            if self.stop_process():
                                self.clean_exit = True
                    elif message == 'force_stop':
                        for instance_link in self.server_links:
                            instance_link.stop()

                        self.clean_exit = True
                        for _ in range(10):
                            self.process.send_signal(signal.SIGKILL)
                            time.sleep(0.01)
                except OSError:
                    pass
        except GeneratorExit:
            self.stop_process()
        except:
            logger.exception('Exception in messaging thread', 'server',
                server_id=self.server.id,
            )
            self.stop_process()

    @interrupter
    def _startup_keepalive_thread(self):
        try:
            error_count = 0

            while not self.startup_interrupt:
                try:
                    doc = self.collection.find_one_and_update({
                        '_id': self.server.id,
                        'availability_group': \
                            settings.local.host.availability_group,
                        'instances.instance_id': self.id,
                    }, {'$set': {
                        'instances.$.ping_timestamp': utils.now(),
                    }}, {
                        '_id': False,
                        'instances': True,
                    }, return_document=True)

                    yield

                    if not doc:
                        doc = self.collection.find_one({
                            '_id': self.server.id,
                        })

                        doc_hosts = ((doc or {}).get('hosts') or [])
                        if settings.local.host_id in doc_hosts:
                            logger.error(
                                'Startup doc lost, stopping server', 'server',
                                server_id=self.server.id,
                                instance_id=self.id,
                                cur_timestamp=utils.now(),
                            )

                        self.sock_interrupt = True
                        return
                    else:
                        error_count = 0

                    yield
                except GeneratorExit:
                    self.stop_process()
                except:
                    error_count += 1
                    if error_count >= 10 and self.stop_process():
                        logger.exception(
                            'Failed to update startup ping, stopping server',
                            'server',
                            server_id=self.server.id,
                        )
                        break

                    logger.exception('Failed to update startup ping',
                        'server',
                        server_id=self.server.id,
                    )
                    time.sleep(1)

                yield interrupter_sleep(3)
        except GeneratorExit:
            self.stop_process()

    @interrupter
    def _keep_alive_thread(self):
        try:
            error_count = 0

            while not self.interrupt:
                if settings.local.vpn_state == DISABLED:
                    logger.warning(
                        'VPN server disabled',
                        'server',
                        message=settings.local.notification,
                    )
                    if self.stop_process():
                        return
                    continue

                try:
                    doc = self.collection.find_one_and_update({
                        '_id': self.server.id,
                        'availability_group': \
                            settings.local.host.availability_group,
                        'instances.instance_id': self.id,
                    }, {'$set': {
                        'instances.$.ping_timestamp': utils.now(),
                    }}, {
                        '_id': False,
                        'instances': True,
                    }, return_document=True)

                    yield

                    if not doc:
                        doc = self.collection.find_one({
                            '_id': self.server.id,
                        })

                        doc_hosts = ((doc or {}).get('hosts') or [])
                        if settings.local.host_id in doc_hosts and \
                                not self.sock_interrupt:
                            logger.error(
                                'Instance doc lost, stopping server. ' +
                                'Check datetime settings',
                                'server',
                                server_id=self.server.id,
                                instance_id=self.id,
                                cur_timestamp=utils.now(),
                            )

                        if self.stop_process():
                            break
                        else:
                            time.sleep(1)
                            continue
                    else:
                        error_count = 0

                    yield
                except GeneratorExit:
                    self.stop_process()
                except:
                    error_count += 1
                    if error_count >= 10 and self.stop_process():
                        logger.exception(
                            'Failed to update server ping, stopping server',
                            'server',
                            server_id=self.server.id,
                        )
                        break

                    logger.exception('Failed to update server ping',
                        'server',
                        server_id=self.server.id,
                    )
                    time.sleep(2)

                yield interrupter_sleep(settings.vpn.server_ping)
        except GeneratorExit:
            self.stop_process()

    @interrupter
    def _route_ad_keep_alive_thread(self):
        try:
            while not self.interrupt:
                try:
                    for ra_id in self.route_advertisements.copy():
                        yield

                        response = self.routes_collection.update_one({
                            '_id': ra_id,
                            'instance_id': self.id,
                        }, {'$set': {
                            'timestamp': utils.now(),
                        }})

                        if not response.modified_count:
                            logger.error(
                                'Lost route advertisement reserve',
                                'server',
                                server_id=self.server.id,
                                instance_id=self.id,
                                route_id=ra_id,
                            )
                            try:
                                self.route_advertisements.remove(ra_id)
                            except KeyError:
                                pass

                    if not self.route_advertisements and \
                            self.advertise_args:
                        yield

                        vpc_region, vpc_id, networks, advertise_resources = \
                            self.advertise_args
                        self.reserve_route_advertisement(
                            vpc_region, vpc_id, networks,
                            advertise_resources=advertise_resources)

                    yield
                except GeneratorExit:
                    pass
                except:
                    logger.exception(
                        'Failed to update route advertisement',
                        'server',
                        server_id=self.server.id,
                    )
                    time.sleep(1)

                yield interrupter_sleep(settings.vpn.route_ping)
        except GeneratorExit:
            pass

    def init_route_advertisements(self):
        advertise_networks = []
        advertise_resources = {}
        advertise_vpc_region = None
        advertise_vpc_id = None
        for route in self.server.get_routes(include_server_links=True):
            advertise = route['advertise']
            vpc_region = route['vpc_region']
            vpc_id = route['vpc_id']
            network = route['network']

            if route['net_gateway']:
                continue

            netmap = route.get('nat_netmap')
            if netmap:
                network = netmap

            if advertise or (vpc_region and vpc_id):
                advertise_networks.append(network)
                if vpc_region and vpc_id and not advertise_vpc_id:
                    advertise_vpc_region = vpc_region
                    advertise_vpc_id = vpc_id
                route_resource = route.get('advertise_resource')
                if route_resource:
                    advertise_resources[network] = route_resource

        if advertise_networks:
            self.reserve_route_advertisement(
                advertise_vpc_region, advertise_vpc_id, advertise_networks,
                advertise_resources=advertise_resources)

    def clear_route_advertisements(self):
        for ra_id in self.route_advertisements.copy():
            self.routes_collection.delete_one({
                '_id': ra_id,
                'instance_id': self.id,
            })

    def reserve_route_advertisement(self, vpc_region, vpc_id, networks,
            advertise_resources=None):
        cloud_provider = settings.app.cloud_provider
        if not cloud_provider:
            return

        self.advertise_args = (vpc_region, vpc_id, networks,
            advertise_resources)

        oracle_api_delay = settings.app.oracle_api_delay / 1000
        timestamp_spec = utils.now() - datetime.timedelta(
            seconds=settings.vpn.route_ping_ttl)

        try:
            vxlan_addr = None
            vxlan_addr6 = None
            if self.vxlan:
                vxlan_addr = self.vxlan.vxlan_addr
                vxlan_addr6 = self.vxlan.vxlan_addr6

            self.routes_collection.update_one({
                '_id': self.server.id,
                '$or': [
                    {'timestamp': {'$lt': timestamp_spec}},
                    {'instance_id': self.id},
                ],
            }, {'$set': {
                'instance_id': self.id,
                'server_id': self.server.id,
                'vpc_region': vpc_region,
                'vpc_id': vpc_id,
                'networks': networks,
                'vxlan_addr': vxlan_addr,
                'vxlan_addr6': vxlan_addr6,
                'timestamp': utils.now(),
            }}, upsert=True)

            for network in networks:
                resource = None
                if advertise_resources:
                    resource = advertise_resources.get(network)

                if cloud_provider == 'aws':
                    utils.add_vpc_route(network,
                        route_table_ids=resource)
                elif cloud_provider == 'oracle':
                    utils.oracle_add_route(network,
                        route_table_ids=resource)
                    time.sleep(oracle_api_delay)
                elif cloud_provider == 'pritunl':
                    utils.pritunl_cloud_add_route(network,
                        route_table_ids=resource)
                else:
                    logger.error('Unknown cloud provider type', 'server',
                        cloud_provider=settings.app.cloud_provider,
                        network=network,
                    )

            if self.vxlan:
                for network in networks:
                    if network == self.server.network:
                        vxlan_net = self.vxlan.vxlan_net
                        if cloud_provider == 'aws':
                            utils.add_vpc_route(vxlan_net)
                        elif cloud_provider == 'oracle':
                            utils.oracle_add_route(vxlan_net)
                            time.sleep(oracle_api_delay)
                        elif cloud_provider == 'pritunl':
                            utils.pritunl_cloud_add_route(vxlan_net)

                    elif network == self.server.network6:
                        vxlan_net6 = utils.net4to6x64(
                            settings.vpn.ipv6_prefix,
                            self.vxlan.vxlan_net,
                        )
                        if cloud_provider == 'aws':
                            utils.add_vpc_route(vxlan_net6)
                        elif cloud_provider == 'oracle':
                            utils.oracle_add_route(vxlan_net6)
                            time.sleep(oracle_api_delay)
                        elif cloud_provider == 'pritunl':
                            utils.pritunl_cloud_add_route(vxlan_net6)

            self.tables_clear(networks=networks)

            logger.info('Advertising routes', 'server',
                server_id=self.server.id,
                instance_id=self.id,
                cloud_provider=cloud_provider,
                networks=networks,
            )

            if self.vxlan:
                messenger.publish('instance', ['route_advertised',
                    self.server.id, self.vxlan.vxlan_addr,
                    self.vxlan.vxlan_addr6, networks])

            self.route_advertisements.add(self.server.id)
        except pymongo.errors.DuplicateKeyError:
            doc = self.routes_collection.find_one({
                '_id': self.server.id,
            })

            if doc and doc.get('instance_id') != self.id:
                vxlan_addr = doc.get('vxlan_addr')
                vxlan_addr6 = doc.get('vxlan_addr6')
                if vxlan_addr or vxlan_addr6:
                    for network in doc.get('networks', []):
                        self.tables_add(vxlan_addr, vxlan_addr6, network)

            return
        except:
            logger.exception('Failed to add vpc route', 'server',
                server_id=self.server.id,
                instance_id=self.id,
                vpc_region=vpc_region,
                vpc_id=vpc_id,
                networks=networks,
            )

    def start_wg(self):
        self.wg_started = True

        try:
            utils.check_call_silent([
                'ip', 'link',
                'add', 'dev', 'wgh0',
                'type', 'wireguard',
            ])
        except subprocess.CalledProcessError:
            pass

        try:
            private_key = utils.check_output_logged([
                'wg', 'genkey',
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to generate wg private key', 'server',
                server_id=self.server.id,
            )
            raise

        try:
            public_key = utils.check_output_logged([
                'wg', 'pubkey',
            ], input=private_key)
        except subprocess.CalledProcessError:
            logger.exception('Failed to get wg public key', 'server',
                server_id=self.server.id,
            )
            raise

        with open(self.wg_private_key_path, 'w') as privatekey_file:
            os.chmod(self.wg_private_key_path, 0o600)
            privatekey_file.write(private_key)

        self.wg_private_key = private_key.strip()
        self.wg_public_key = public_key.strip()

        try:
            utils.check_call_silent([
                'ip', 'link',
                'del', 'dev', self.interface_wg,
            ])
        except subprocess.CalledProcessError:
            pass

        try:
            utils.check_output_logged([
                'ip', 'link',
                'add', 'dev', self.interface_wg,
                'type', 'wireguard',
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to add wg interface', 'server',
                server_id=self.server.id,
            )
            raise

        if self.server.mss_fix:
            try:
                utils.check_call_silent([
                    'ip', 'link',
                    'set', 'dev', self.interface_wg,
                    'mtu', '%s' % self.server.mss_fix,
                ])
            except subprocess.CalledProcessError:
                pass

        server_addr = utils.get_network_gateway_cidr(
            self.server.network_wg)
        try:
            utils.check_output_logged([
                'ip', 'address',
                'add', 'dev', self.interface_wg,
                server_addr,
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to add wg ip', 'server',
                server_id=self.server.id,
            )
            raise

        if self.server.ipv6:
            server_addr6 = utils.get_network_gateway_cidr(
                self.server.network6_wg)

            try:
                utils.check_output_logged([
                    'ip', '-6', 'address',
                    'add', 'dev', self.interface_wg,
                    server_addr6,
                ])
            except subprocess.CalledProcessError:
                logger.exception('Failed to add wg ipv6', 'server',
                    server_id=self.server.id,
                )
                raise

        try:
            utils.check_output_logged([
                'wg', 'set', self.interface_wg,
                'listen-port', '%s' % self.server.port_wg,
                'private-key', self.wg_private_key_path,
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to configure wg', 'server',
                server_id=self.server.id,
            )
            raise

        try:
            utils.check_output_logged([
                'ip', 'link',
                'set', self.interface_wg, 'up',
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to start wg interface', 'server',
                server_id=self.server.id,
            )
            raise

    def stop_wg(self):
        if not self.wg_started:
            return

        try:
            utils.check_output_logged([
                'ip', 'link',
                'set', self.interface_wg, 'down',
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to stop wg interface', 'server',
                server_id=self.server.id,
            )

        try:
            utils.check_output_logged([
                'ip', 'link',
                'del', 'dev', self.interface_wg,
            ])
        except subprocess.CalledProcessError:
            logger.exception('Failed to del wg interface', 'server',
                server_id=self.server.id,
            )

    def connect_wg(self, wg_public_key, virt_address, virt_address6,
            network_links, network_links6, preshared_key=None):
        allowed_ips = virt_address.split('/')[0] + '/32'
        if self.server.ipv6 and virt_address6:
            allowed_ips += ',' + virt_address6.split('/')[0] + '/128'

        for network_link in network_links:
            allowed_ips += ',' + network_link

        for network_link in network_links6:
            allowed_ips += ',' + network_link

        args = [
            'wg', 'set', self.interface_wg,
            'peer', wg_public_key,
        ]

        psk_path = None
        if preshared_key:
            psk_path = os.path.join(
                self._temp_path, WG_PSK_NAME % utils.rand_str(32))
            args += ['preshared-key', psk_path]

        args += [
            'persistent-keepalive', '10',
            'allowed-ips', allowed_ips,
        ]

        try:
            if psk_path:
                psk_fd = os.open(psk_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(psk_fd, 'w') as psk_file:
                    psk_file.write(preshared_key + '\n')

            utils.check_output_logged(args)
        except subprocess.CalledProcessError:
            logger.exception('Failed to add wg peer', 'server',
                server_id=self.server.id,
            )
            raise
        finally:
            if psk_path:
                try:
                    os.remove(psk_path)
                except OSError:
                    pass

    def disconnect_wg(self, wg_public_key, reason=""):
        self.server.output.push_message('wg-client-kill "%s"' % reason)
        for i in range(10):
            try:
                utils.check_output_logged([
                    'wg', 'set', self.interface_wg,
                    'peer', wg_public_key,
                    'remove',
                ])
                break
            except subprocess.CalledProcessError:
                if i < 9:
                    logger.exception(
                        'Failed to remove wg peer, retrying...',
                        'server',
                        server_id=self.server.id,
                    )
                else:
                    logger.exception(
                        'Failed to remove wg peer, stopping server',
                        'server',
                        server_id=self.server.id,
                    )
                    self.stop_process()
            time.sleep(0.5)

        self.instance_com.clients.disconnected(wg_public_key)

    def start_threads(self, cursor_id):
        thread = threading.Thread(name="InstanceSub",
            target=self._sub_thread, args=(cursor_id,))
        thread.daemon = True
        thread.start()

        thread = threading.Thread(name="InstanceKeepAlive",
            target=self._keep_alive_thread)
        thread.daemon = True
        thread.start()

        thread = threading.Thread(name="InstanceRouteKeepAlive",
            target=self._route_ad_keep_alive_thread)
        thread.daemon = True
        thread.start()

    def _run_thread(self, send_events):
        from pritunl.server.utils import get_by_id

        logger.info('Starting vpn server', 'server',
            server_id=self.server.id,
            instance_id=self.id,
            instances=self.server.instances,
            instances_count=self.server.instances_count,
            route_count=len(self.server.routes),
            network=self.server.network,
            network6=self.server.network6,
            ovpn_dco=self.server.ovpn_dco,
            dynamic_firewall=self.server.dynamic_firewall,
            bypass_sso_auth=self.server.bypass_sso_auth,
            geo_sort=self.server.geo_sort,
            force_connect=self.server.force_connect,
            sso_auth=self.server.sso_auth,
            sso_webauth=self.server.sso_webauth,
            route_dns=self.server.route_dns,
            device_auth=self.server.device_auth,
            host_id=settings.local.host.id,
            host_address=settings.local.host.local_addr,
            host_address6=settings.local.host.local_addr6,
            host_networks=settings.local.host.local_networks,
            cur_timestamp=utils.now(),
            libipt=settings.vpn.lib_iptables,
            kem=settings.vpn.kem,
            kem_key=bool(self.server.auth_kem_public_key),
        )

        if self.server.dh_param_bits < 2048:
            logger.info('Regenerating DH params to 2048 bits',
                'server',
                server_id=self.server.id,
                instance_id=self.id,
            )
            self.server.dh_param_bits = 2048
            self.server.commit('dh_param_bits')
            self.server.queue_dh_params(block=True)
            event.Event(type=SERVERS_UPDATED)

        def timeout():
            logger.error(
                'Server startup timed out, stopping server. ' +
                'Use clear-message-cache command.',
                'server',
                server_id=self.server.id,
                instance_id=self.id,
                state=self.state,
            )
            self.stop_process()

        startup_keepalive_thread = threading.Thread(
            name="InstanceStartupKeepAlive",
            target=self._startup_keepalive_thread)
        startup_keepalive_thread.daemon = True

        self.state = 'init'
        if self.server.debug:
            self.server.output.push_message('State: ' + self.state)
        timer = threading.Timer(settings.vpn.startup_timeout, timeout)
        timer.daemon = True
        timer.start()

        try:
            self.resources_acquire()

            cursor_id = self.get_cursor_id()

            if self.is_interrupted():
                return

            self.state = 'temp_path'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self._temp_path = utils.get_temp_path()
            self.ovpn_conf_path = os.path.join(
                self._temp_path, OVPN_CONF_NAME)
            self.wg_private_key_path = os.path.join(
                self._temp_path, WG_PRIVATE_KEY_NAME)

            if self.is_interrupted():
                return

            self.state = 'ip_forwarding'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.enable_ip_forwarding()

            if self.is_interrupted():
                return

            if self.server.ovpn_dco:
                self.state = 'ovpn_dco'
                try:
                    utils.check_call_silent([
                        'modprobe',
                        'ovpn',
                    ])
                except:
                    pass
                try:
                    utils.check_call_silent([
                        'modprobe',
                        'ovpn-dco-v2',
                    ])
                except:
                    pass

            self.state = 'bridge_start'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.bridge_start()

            if self.is_interrupted():
                return

            if self.server.replicating and self.server.vxlan:
                try:
                    self.state = 'get_vxlan'
                    if self.server.debug:
                        self.server.output.push_message('State: ' + self.state)
                    self.vxlan = vxlan.get_vxlan(self.server.id, self.id,
                        self.server.ipv6)

                    if self.is_interrupted():
                        return

                    self.state = 'start_vxlan'
                    if self.server.debug:
                        self.server.output.push_message('State: ' + self.state)
                    self.vxlan.start()

                    if self.is_interrupted():
                        return
                except:
                    logger.exception('Failed to setup server vxlan', 'vxlan',
                        server_id=self.server.id,
                        instance_id=self.id,
                    )

            self.state = 'generate_ovpn_conf'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.generate_ovpn_conf()

            if self.is_interrupted():
                return

            self.state = 'generate_iptables_rules'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.generate_iptables_rules()

            if self.server.wg:
                self.state = 'generate_iptables_rules_wg'
                if self.server.debug:
                    self.server.output.push_message('State: ' + self.state)
                self.generate_iptables_rules_wg()

            if self.is_interrupted():
                return

            self.state = 'publish'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.publish('started')

            if self.is_interrupted():
                return

            self.state = 'startup_keepalive'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            startup_keepalive_thread.start()

            if self.is_interrupted():
                return

            self.state = 'clear_table_rules'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.tables_clear()

            self.state = 'upsert_iptables_rules'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.iptables.upsert_rules()

            if self.server.wg:
                self.state = 'upsert_iptables_rules_wg'
                if self.server.debug:
                    self.server.output.push_message('State: ' + self.state)
                self.iptables_wg.upsert_rules()

            if self.is_interrupted():
                return

            if self.server.dynamic_firewall:
                self.state = 'dyanmic_firewall'
                if self.server.debug:
                    self.server.output.push_message('State: ' + self.state)
                firewall.open_server(self.server.id, self.id,
                    self.server.port, self.server.protocol,
                    self.server.port_wg if self.server.wg else 0)

                if self.is_interrupted():
                    return

            self.state = 'init_route_advertisements'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.init_route_advertisements()

            if self.is_interrupted():
                return

            self.state = 'openvpn_start'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.process = self.openvpn_start()
            self.start_threads(cursor_id)
            self.openvpn_output()

            if self.is_interrupted():
                return

            self.state = 'instance_com_start'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)
            self.instance_com = ServerInstanceCom(self.server, self)
            self.instance_com.start()

            if self.is_interrupted():
                return

            if send_events:
                self.state = 'events'
                if self.server.debug:
                    self.server.output.push_message('State: ' + self.state)
                event.Event(type=SERVERS_UPDATED)
                event.Event(type=SERVER_HOSTS_UPDATED,
                    resource_id=self.server.id)
                for org_id in self.server.organizations:
                    event.Event(type=USERS_UPDATED, resource_id=org_id)

                    if self.is_interrupted():
                        return

            for link_doc in self.server.links:
                if self.server.id > link_doc['server_id']:
                    linked_server = get_by_id(link_doc['server_id'])
                    if not linked_server:
                        continue

                    self.state = 'instance_link'
                    if self.server.debug:
                        self.server.output.push_message('State: ' + self.state)
                    instance_link = ServerInstanceLink(
                        server=self.server,
                        linked_server=linked_server,
                    )
                    self.server_links.append(instance_link)
                    instance_link.start()

                    if self.is_interrupted():
                        return

            if self.server.wg:
                self.state = 'start_wg'
                if self.server.debug:
                    self.server.output.push_message('State: ' + self.state)
                self.start_wg()

            self.state = 'running'
            if self.server.debug:
                self.server.output.push_message('State: ' + self.state)

            self.bridge_up()

            if self.is_interrupted():
                return

            timer.cancel()
            self.startup_interrupt = True

            plugins.caller(
                'server_start',
                host_id=settings.local.host_id,
                host_name=settings.local.host.name,
                server_id=self.server.id,
                server_name=self.server.name,
                wg=self.server.wg,
                port=self.server.port,
                port_wg=self.server.port_wg,
                protocol=self.server.protocol,
                ipv6=self.server.ipv6,
                ipv6_firewall=self.server.ipv6_firewall,
                network=self.server.network,
                network6=self.server.network6,
                network_wg=self.server.network_wg,
                network6_wg=self.server.network6_wg,
                network_mode=self.server.network_mode,
                network_start=self.server.network_start,
                network_stop=self.server.network_end,
                restrict_routes=self.server.restrict_routes,
                bind_address=self.server.bind_address,
                onc_hostname=None,
                dh_param_bits=self.server.dh_param_bits,
                multi_device=self.server.multi_device,
                dns_servers=self.server.dns_servers,
                search_domain=self.server.search_domain,
                otp_auth=self.server.otp_auth,
                cipher=self.server.cipher,
                hash=self.server.hash,
                inter_client=self.server.inter_client,
                ping_interval=self.server.ping_interval,
                ping_timeout=self.server.ping_timeout,
                ping_interval_wg=self.server.ping_interval_wg,
                ping_timeout_wg=self.server.ping_timeout_wg,
                link_ping_interval=self.server.link_ping_interval,
                link_ping_timeout=self.server.link_ping_timeout,
                max_clients=self.server.max_clients,
                replica_count=self.server.replica_count,
                dns_mapping=self.server.dns_mapping,
                debug=self.server.debug,
                interface=self.interface,
                interface_wg=self.interface_wg,
                bridge_interface=self.bridge_interface,
                vxlan=self.vxlan,
            )
            try:
                while True:
                    if self.process.poll() is not None:
                        break
                    if self.is_interrupted():
                        self.stop_process()
                    time.sleep(0.2)
            finally:
                plugins.caller(
                    'server_stop',
                    host_id=settings.local.host_id,
                    host_name=settings.local.host.name,
                    server_id=self.server.id,
                    server_name=self.server.name,
                    wg=self.server.wg,
                    port=self.server.port,
                    port_wg=self.server.port_wg,
                    protocol=self.server.protocol,
                    ipv6=self.server.ipv6,
                    ipv6_firewall=self.server.ipv6_firewall,
                    network=self.server.network,
                    network6=self.server.network6,
                    network_wg=self.server.network_wg,
                    network6_wg=self.server.network6_wg,
                    network_mode=self.server.network_mode,
                    network_start=self.server.network_start,
                    network_stop=self.server.network_end,
                    restrict_routes=self.server.restrict_routes,
                    bind_address=self.server.bind_address,
                    onc_hostname=None,
                    dh_param_bits=self.server.dh_param_bits,
                    multi_device=self.server.multi_device,
                    dns_servers=self.server.dns_servers,
                    search_domain=self.server.search_domain,
                    otp_auth=self.server.otp_auth,
                    cipher=self.server.cipher,
                    hash=self.server.hash,
                    inter_client=self.server.inter_client,
                    ping_interval=self.server.ping_interval,
                    ping_timeout=self.server.ping_timeout,
                    ping_interval_wg=self.server.ping_interval_wg,
                    ping_timeout_wg=self.server.ping_timeout_wg,
                    link_ping_interval=self.server.link_ping_interval,
                    link_ping_timeout=self.server.link_ping_timeout,
                    max_clients=self.server.max_clients,
                    replica_count=self.server.replica_count,
                    dns_mapping=self.server.dns_mapping,
                    debug=self.server.debug,
                    interface=self.interface,
                    interface_wg=self.interface_wg,
                    bridge_interface=self.bridge_interface,
                    vxlan=self.vxlan,
                )

            if not self.clean_exit:
                event.Event(type=SERVERS_UPDATED)
                self.server.send_link_events()
                logger.LogEntry(
                    message='Server stopped unexpectedly "%s".' % (
                        self.server.name))
        except:
            try:
                self.stop_process()
            except:
                logger.exception('Server stop error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            logger.exception('Server error occurred while running', 'server',
                server_id=self.server.id,
                instance_id=self.id,
            )
        finally:
            timer.cancel()
            self.startup_interrupt = True

            self.interrupt = True
            self.sock_interrupt = True

            try:
                self.bridge_stop()
            except:
                logger.exception('Failed to remove server bridge', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                self.iptables.clear_rules()
            except:
                logger.exception('Server iptables clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                self.tables_clear()
            except:
                logger.exception('Server tables clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                if self.server.wg:
                    self.iptables_wg.clear_rules()
            except:
                logger.exception('Server iptables clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                if self.server.dynamic_firewall:
                    firewall.close_server(self.server.id, self.id,
                        self.server.port, self.server.protocol,
                        self.server.port_wg if self.server.wg else 0)
            except:
                logger.exception('Server firewall clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            if self.vxlan:
                try:
                    self.vxlan.stop()
                except:
                    logger.exception('Failed to stop server vxlan', 'server',
                        server_id=self.server.id,
                        instance_id=self.id,
                    )

            try:
                if self.server.wg:
                    self.stop_wg()
            except:
                logger.exception('Server wg clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                self.collection.update_one({
                    '_id': self.server.id,
                    'instances.instance_id': self.id,
                }, {
                    '$pull': {
                        'instances': {
                            'instance_id': self.id,
                        },
                    },
                    '$inc': {
                        'instances_count': -1,
                    },
                })
                if self._temp_path:
                    utils.rmtree(self._temp_path)
            except:
                logger.exception('Server clean up error', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

            try:
                self.resources_release()
            except:
                logger.exception('Failed to release resources', 'server',
                    server_id=self.server.id,
                    instance_id=self.id,
                )

    def run(self, send_events=False):
        availability_group = settings.local.host.availability_group

        response = self.collection.update_one({
            '_id': self.server.id,
            'status': ONLINE,
            'instances_count': {'$lt': self.server.replica_count},
            '$or': [
                {'availability_group': None},
                {'availability_group': {'$exists': False}},
                {'availability_group': availability_group},
            ],
        }, {
            '$set': {
                'availability_group': availability_group,
            },
            '$push': {
                'instances': {
                    'instance_id': self.id,
                    'host_id': settings.local.host_id,
                    'ping_timestamp': utils.now() + \
                        datetime.timedelta(seconds=30),
                },
            },
            '$inc': {
                'instances_count': 1,
            },
        })

        if not bool(response.modified_count):
            return

        threading.Thread(name="InstanceRun", target=self._run_thread,
            args=(send_events,)).start()

def get_instance(server_id):
    try:
        return _instances[server_id]
    except KeyError:
        return
