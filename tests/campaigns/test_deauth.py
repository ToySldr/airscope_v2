"""Deauth campaign: round-robin clients then broadcast each round, stopping only on
a NEW crackable handshake (a pre-existing one must not end the campaign instantly).

No hardware: the fake array vends a recording radio and a non-blocking ``wait_until``.
A crackable capture is modelled as a plain-PSK PMKID (AKM 2), which ``pmkid_crackable``
counts, so the loop's stop condition fires without building a real 4-way.
"""
from types import SimpleNamespace

from airscope.campaigns.deauth import DeauthCampaign
from airscope.models import Handshake
from airscope.wlan.interface import DeauthResult
from airscope.wlan.lease import Lease

_BSSID = "aa:bb:cc:dd:ee:01"


def _pmkid_hs(client_mac: str) -> Handshake:
    """A crackable capture: plain-PSK PMKID (AKM 2)."""
    return Handshake(bssid=_BSSID, client_mac=client_mac, pmkid=b"\x11" * 16, pmkid_akm=2)


class _FakeRadio:
    """Records deauth_client / deauth_broadcast calls; the lease tunes it (channel-only)."""

    def __init__(self):
        self.current_channel = 6
        self.client_calls: list = []
        self.bcast_calls: list = []
        self.flood_calls: list = []
        self.on_client = None       # test hook: fired after each deauth_client
        self.on_bcast = None        # test hook: fired after each deauth_broadcast
        self.on_flood = None        # test hook: fired after each deauth_flood

    async def set_channel(self, ch, scan=False):
        self.current_channel = ch
        return True

    async def deauth_client(self, ap_bssid, client_bssid, rounds=10):
        self.client_calls.append((ap_bssid, client_bssid, rounds))
        if self.on_client:
            self.on_client()
        return DeauthResult(client_sent=rounds, client_acks=rounds,
                            ap_sent=rounds, ap_acks=rounds, measured=True)

    async def deauth_broadcast(self, ap_bssid, count=20):
        self.bcast_calls.append((ap_bssid, count))
        if self.on_bcast:
            self.on_bcast()
        return count

    async def deauth_flood(self, ap_bssid, client_macs, duration_s=0.5, pace=0.003):
        self.flood_calls.append((ap_bssid, list(client_macs), duration_s))
        if self.on_flood:
            self.on_flood()
        return len(client_macs) * 2 + 2

    async def enable_rx_acks(self):
        pass

    async def disable_rx_acks(self):
        pass

    def acks_seen(self, mac):
        return 1


class _FakeArray:
    """Vends the radio and a non-blocking wait_until; holds the sink dicts the campaign reads."""

    def __init__(self, radio, ap, clients):
        self._radio = radio
        self.access_points = {_BSSID: ap}
        self.clients = clients
        self.forged_macs = set()

    def select_iface(self, channel):
        return self._radio

    def lease(self, channel=None, fake_mac=None, bssid=None, ack_tally=False, iface=None):
        return Lease(self, iface or self._radio, channel=channel, fake_mac=fake_mac,
                     bssid=bssid, ack_tally=ack_tally)

    async def wait_until(self, condition, timeout, poll=0.05):
        return bool(condition())   # no real waiting: evaluate the predicate once


def _target():
    return SimpleNamespace(bssid=_BSSID, channel=6, ssid="TESTNET",
                           pmf_required=False, akm_suites=[2])


def _client(bssid=_BSSID):
    return SimpleNamespace(bssid=bssid)


async def test_floods_clients_and_broadcast_and_stops_on_capture():
    """One off-the-event-loop flood per round sprays all clients + broadcast (see
    WlanInterface.deauth_flood); the kick provokes the handshake, so the campaign stops
    with captured=True."""
    ap = SimpleNamespace(bssid=_BSSID, handshakes={})
    radio = _FakeRadio()
    array = _FakeArray(radio, ap, {"c1": _client(), "c2": _client()})
    camp = DeauthCampaign(array, _target())
    radio.on_flood = lambda: ap.handshakes.__setitem__("c1", _pmkid_hs("c1"))

    await camp._loop()

    assert len(radio.flood_calls) == 1                             # one off-loop flood that round
    assert set(radio.flood_calls[0][1]) == {"c1", "c2"}            # both clients targeted + broadcast
    assert camp.captured is True
    assert camp.client_sent > 0                                    # frames actually went out


async def test_pre_existing_handshake_does_not_stop_instantly():
    """A handshake captured BEFORE the campaign starts is the baseline: the loop still
    runs (deauths its client) rather than exiting at once. It ends here via a stop hook."""
    ap = SimpleNamespace(bssid=_BSSID, handshakes={"old": _pmkid_hs("old")})
    radio = _FakeRadio()
    array = _FakeArray(radio, ap, {"c1": _client()})
    camp = DeauthCampaign(array, _target())
    radio.on_flood = lambda: setattr(camp, "stopped", True)        # end after one flood

    await camp._loop()

    assert len(radio.flood_calls) == 1                             # it DID flood, not short-circuit
    assert radio.flood_calls[0][1] == ["c1"]                       # targeting its one client
    assert camp.captured is False                                  # no NEW capture beyond baseline


async def test_no_clients_broadcasts_each_round():
    """With no known clients the campaign still broadcasts; the broadcast provokes the
    capture and it stops."""
    ap = SimpleNamespace(bssid=_BSSID, handshakes={})
    radio = _FakeRadio()
    array = _FakeArray(radio, ap, {})
    camp = DeauthCampaign(array, _target())
    radio.on_flood = lambda: ap.handshakes.__setitem__("c1", _pmkid_hs("c1"))

    await camp._loop()

    assert len(radio.flood_calls) == 1                            # broadcast-only flood still runs
    assert radio.flood_calls[0][1] == []                          # no clients to target
    assert camp.captured is True


def test_visible_requires_psk_and_no_pmf():
    assert DeauthCampaign.visible(SimpleNamespace(pmf_required=False, akm_suites=[2])) is True
    assert DeauthCampaign.visible(SimpleNamespace(pmf_required=False, akm_suites=[8])) is False   # SAE
    assert DeauthCampaign.visible(SimpleNamespace(pmf_required=False, akm_suites=[])) is False    # WEP/open
    assert DeauthCampaign.visible(SimpleNamespace(pmf_required=True, akm_suites=[2])) is False    # PMF
