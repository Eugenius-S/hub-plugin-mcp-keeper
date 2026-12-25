"""New lines of the hub's journal, read cheaply: the whole state of a hub is tens of MB and takes seconds of CPU to load,
so the plugin loads it only when something it needs has been written since the last look."""
import os

HEAD = 160            # the start of the first line (its number and time): another one - the journal was rotated
BACK = 1 << 20        # how far back the start of the last, half-written line is looked for


class Tail:
    def __init__(self, path):
        self.path, self.head, self.at = path, None, 0

    def look(self):
        """The whole lines appended since the last look (bytes); None - it cannot be told what is new (the first look,
        a rotation, an unreadable file): load the state."""
        try:
            with open(self.path, "rb") as f:
                head = f.read(HEAD).split(b"\n", 1)[0]
                size = f.seek(0, 2)
                if head != self.head or size < self.at:
                    back = max(0, size - BACK)
                    f.seek(back)
                    cut = f.read(size - back).rfind(b"\n")
                    self.head, self.at = head, back + cut + 1 if cut >= 0 else size
                    return None
                f.seek(self.at)
                out = []
                for line in f:
                    if not line.endswith(b"\n"):   # still being written: the next look takes it whole
                        break
                    self.at += len(line)
                    out.append(line)
                return out
        except OSError:
            self.head = None
            return None


def posted(line, plugin):
    """A post to the plugin's channel."""
    return b'"ext.post"' in line[:400] and b'"%s"' % plugin.encode() in line
