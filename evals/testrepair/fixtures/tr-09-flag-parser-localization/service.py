from parser import parse_flags


def enabled(flags, name):
    return name in parse_flags(flags)
