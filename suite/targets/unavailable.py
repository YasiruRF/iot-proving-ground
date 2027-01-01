"""Platforms in the plan that cannot be installed today. Every test is reported as Blocked with the reason."""
from ..core import Blocked
from .base import BaseTarget


class Unavailable(BaseTarget):
    why = ""
    checked = "2027-01-01"

    def up(self):
        raise Blocked(f"{self.label} cannot be installed from official sources (checked {self.checked}): {self.why}")

    def down(self):
        """Nothing was started."""
