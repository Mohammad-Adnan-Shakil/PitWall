"""Request limits for the public API.

Counts live in memory, so a restart clears them. That is acceptable here: the
LLM provider enforces its own daily cap, and these limits exist to share that
cap fairly between visitors. They assume a single API process.
"""
import ipaddress
import threading
import time
from collections import deque

DAY = 86_400


class LimitReached(Exception):
    def __init__(self, message, retry_after, status):
        super().__init__(message)
        self.message, self.retry_after, self.status = message, retry_after, status


def client_key(address):
    """One key per visitor. IPv6 users control a whole /64, so group by that."""
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return "unknown"
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


class Limits:
    def __init__(self, per_minute, per_day, global_per_day, clock=time.time):
        self.per_minute, self.per_day = per_minute, per_day
        self.global_per_day, self.clock = global_per_day, clock
        self.lock = threading.Lock()
        self.day, self.used, self.clients = None, 0, {}

    def _roll_day(self, now):
        # UTC days, the same as the LLM provider's quota.
        if int(now // DAY) != self.day:
            self.day, self.used, self.clients = int(now // DAY), 0, {}

    def take(self, key):
        """Count one question, or raise LimitReached and count nothing."""
        with self.lock:
            now = self.clock()
            self._roll_day(now)
            tomorrow = int(DAY - now % DAY) + 1
            if self.used >= self.global_per_day:
                raise LimitReached("Pitwall runs on a free AI quota, and today's is used "
                                   "up. It resets at 00:00 UTC.", tomorrow, 503)
            today, recent = self.clients.get(key, (0, deque()))
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if today >= self.per_day:
                raise LimitReached("You have reached today's question limit. It resets "
                                   "at 00:00 UTC.", tomorrow, 429)
            if len(recent) >= self.per_minute:
                oldest = recent[0] if recent else now
                raise LimitReached("Too many questions at once. Please wait a moment.",
                                   int(oldest + 60 - now) + 1, 429)
            recent.append(now)
            self.clients[key] = (today + 1, recent)
            self.used += 1

    def refund(self, key):
        """Give back the daily counts for a question that used no LLM call.
        The per-minute count stays, so refusals cannot be used to flood."""
        with self.lock:
            if key in self.clients and self.used:
                today, recent = self.clients[key]
                self.clients[key] = (max(0, today - 1), recent)
                self.used -= 1
