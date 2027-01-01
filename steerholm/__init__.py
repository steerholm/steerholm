# A release's version only in the commit it is tagged from; `<release>+dev`
# everywhere else, so no other build reports a released version (RELEASING.md).
__version__ = "0.1.2+dev"

# Every holm process — the CLI, and the daemon's connections to remote servers —
# trusts the certificates the OS trusts, not a bundle of its own: a root a
# company or an antivirus that inspects HTTPS installed is trusted with nothing
# to set, and the frozen binary's own OpenSSL needs no system paths.
import truststore as _truststore

_truststore.inject_into_ssl()
