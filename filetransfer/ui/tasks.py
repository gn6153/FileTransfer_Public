"""One approved transfer, as it waits in the queue and runs.

A task carries everything it needs from the moment the user approved it, so that what runs does not depend on what
the window shows by then. Nothing here writes a file: `fn` is the same copy, send or receive code as before.
"""
from itertools import count

from ..transfer import TransferControl


_numbers = count(1)


class Task:
    def __init__(self, kind, source_site, target_site, *, where, unit, number, size, rule_label, fn, args=(),
                 plan=(), policy=None, mode="normal", base="", target_root=None, site=None, keys=(), names=(),
                 seq_retry=None, warned=(), single=None, offer=None):
        self.key = next(_numbers)
        self.kind = kind                    # "get", "send" or "receive"
        self.source_site, self.target_site = source_site, target_site
        self.where, self.unit, self.number, self.size = where, unit, number, size
        self.rule_label = rule_label
        self.fn, self.args = fn, args       # run as fn(*args, progress=, on_result=, on_start=, control=)
        self.plan, self.policy = tuple(plan), policy
        self.mode, self.base, self.target_root, self.site = mode, base, target_root, site
        self.keys = frozenset(keys)         # what it writes: used to keep the same file out of the queue twice
        self.names = tuple(names)
        self.seq_retry = seq_retry
        self.warned = set(warned)           # 상대가 받는 중이라고 이미 알린 파일
        self.single = single                # 파일 하나 전송이면 그 이름(결과가 하나로 온다)
        self.offer = offer
        self.control = TransferControl()
        self.future = None

    @property
    def sends(self):
        return self.kind == "send"

    @property
    def arrow(self):
        return "⬆" if self.sends else "⬇"

    @property
    def what(self):
        return f"{self.unit} {self.number:,}개"

    @property
    def label(self):
        """What was chosen, so that the lines of the queue can be told apart."""
        if not self.names:
            return self.where
        first = str(self.names[0]).replace("/", "\\")
        chosen = first if len(self.names) == 1 else f"{first} 외 {len(self.names) - 1:,}개"
        return chosen if self.where == "작업 폴더" else f"{self.where}\\{chosen}"

    @property
    def title(self):
        """The first part names the job in the log list."""
        return f"{self.label} · {self.source_site} → {self.target_site} · {self.what}"
