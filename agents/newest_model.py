import fnmatch
import re


def newest(names, pattern):
    def rank(name):
        return [int(number) for number in re.findall(r"\d+", name)], -len(name)

    return max(fnmatch.filter(names, pattern), key=rank, default=None)
