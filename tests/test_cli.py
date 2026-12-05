from avswitch.transport import is_read_only


def test_any_single_show_command_allowed():
    for c in ["show interfaces ethernet 1/1/9", "show statistics ethernet 1/1/9",
              "show logging", "show ip multicast vlan 169", "SHOW version",
              "show running-config | include vlan"]:
        assert is_read_only(c), c


def test_non_show_and_injection_refused():
    for c in ["configure terminal", "write memory", "reload", "clear statistics",
              "show version\nconfigure terminal", "show version\rreload", "show version; reload",
              "showx", "show", "", "no show", " sh version", "show " + "x" * 300, None]:
        assert not is_read_only(c), repr(c)
