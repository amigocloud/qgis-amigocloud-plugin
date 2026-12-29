"""An account that logged in with email and password (OAuth2).

The password is exchanged for two tokens and then forgotten. The access token
goes with every request, in a header. The refresh token is only used to get the
next access token.
"""
import threading
import time

# How AmigoCloud knows this plugin. It identifies the app and is not a secret.
CLIENT_ID = "iiyY1HCiQaxeOJWebbyBzE4FbOOmiFld5CaiMRmx"


class Login:
    """Shared by every request of a connection, from several threads."""

    def __init__(self, email, access, refresh, renew_at=0.0):
        self.email = email
        self.access = access
        self.refresh = refresh
        self.renew_at = float(renew_at or 0)    # seconds since 1970; 0: not known
        self.changed = False                    # renewed, and not stored since
        self._lock = threading.Lock()

    @classmethod
    def from_answer(cls, email, answer):
        login = cls(email, "", "")
        login._take(answer)
        return login

    def __repr__(self):
        return "Login()"        # the tokens must not reach a log

    def current(self, ask):
        """An access token that should work. ``ask(refresh)`` returns the server's
        answer to a renewal."""
        if self.renew_at and time.time() >= self.renew_at:
            return self.renew(self.access, ask)
        return self.access

    def renew(self, refused, ask):
        """A token to use instead of ``refused``, which another thread may already
        have replaced: a renewal ends the access token before it."""
        with self._lock:
            if self.access == refused:
                self._take(ask(self.refresh))
                self.changed = True
            return self.access

    def _take(self, answer):
        self.access = str(answer["access_token"])
        self.refresh = str(answer.get("refresh_token") or self.refresh)
        seconds = float(answer.get("expires_in") or 0)
        # Early, so that work which begins now does not outlive the token.
        self.renew_at = time.time() + seconds * 0.9 if seconds else 0.0
