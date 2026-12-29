"""TLS to the console: normal verification, or a pinned certificate.

A UNVR usually has a self-signed certificate. Pinning reads the certificate
the console presents, compares its SHA-256 fingerprint with the configured
one, and then trusts exactly that certificate. Python's ssl module verifies
it again on every connection, so nothing secret is sent before the check.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import ssl

HANDSHAKE_TIMEOUT = 10.0


class CertificateError(Exception):
    """The console's certificate is not the expected one."""


def normalize_fingerprint(text: str) -> str:
    """Return a SHA-256 fingerprint as 64 lower-case hex digits."""
    digits = re.sub(r"^sha-?256( fingerprint)?\s*[=:]\s*", "", text.strip(), flags=re.IGNORECASE)
    digits = re.sub(r"[:\s]", "", digits).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digits):
        raise ValueError("a SHA-256 fingerprint has 64 hex digits")
    return digits


def format_fingerprint(fingerprint: str) -> str:
    """Return a fingerprint the way browsers and openssl show it."""
    return ":".join(fingerprint[i : i + 2] for i in range(0, len(fingerprint), 2)).upper()


async def presented_certificate(host: str, port: int) -> bytes:
    """Return the certificate a server presents, in DER, without trusting it.

    The connection is closed right after the handshake; no data is sent.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    async with asyncio.timeout(HANDSHAKE_TIMEOUT):
        _, writer = await asyncio.open_connection(host, port, ssl=context)
    try:
        der: bytes | None = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.transport.abort()
    if der is None:
        raise CertificateError(f"{host}:{port} presented no certificate")
    return der


def trust_only(der: bytes) -> ssl.SSLContext:
    """Return a context that accepts this certificate and no other."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The certificate itself is checked, so the name in it adds nothing.
    context.check_hostname = False
    context.verify_flags |= ssl.VerifyFlags.VERIFY_X509_PARTIAL_CHAIN
    context.verify_flags &= ~ssl.VerifyFlags.VERIFY_X509_STRICT
    context.load_verify_locations(cadata=der)
    return context


class Trust:
    """Makes TLS contexts for one port of the console."""

    def __init__(self, host: str, port: int, fingerprint: str | None, setting: str) -> None:
        """``setting`` is the variable that error messages point to."""
        self.host = host
        self.port = port
        self.fingerprint = fingerprint
        self.setting = setting
        self._context: ssl.SSLContext | None = None

    async def context(self) -> ssl.SSLContext:
        """Return the context, checking the pinned fingerprint the first time."""
        if self._context is None:
            if self.fingerprint is None:
                self._context = ssl.create_default_context()
            else:
                der = await presented_certificate(self.host, self.port)
                seen = hashlib.sha256(der).hexdigest()
                if seen != self.fingerprint:
                    raise CertificateError(self._mismatch(seen))
                self._context = trust_only(der)
        return self._context

    async def explain(self, err: ssl.SSLCertVerificationError) -> CertificateError:
        """Turn a failed verification into a message that says what to do."""
        # The next attempt reads the certificate again, in case it was renewed.
        self._context = None
        try:
            der = await presented_certificate(self.host, self.port)
        except (OSError, TimeoutError, CertificateError):
            return CertificateError(f"Certificate check failed: {err.verify_message}")
        seen = hashlib.sha256(der).hexdigest()
        if self.fingerprint is None:
            return CertificateError(
                f"The certificate of {self.host}:{self.port} is not signed by a known authority."
                f" If its fingerprint is right, set {self.setting}={format_fingerprint(seen)}"
            )
        if seen != self.fingerprint:
            return CertificateError(self._mismatch(seen))
        return CertificateError(f"The pinned certificate is not usable: {err.verify_message}")

    def _mismatch(self, seen: str) -> str:
        return (
            f"The certificate of {self.host}:{self.port} is not the one in {self.setting}."
            f" It has the fingerprint {format_fingerprint(seen)}"
        )
