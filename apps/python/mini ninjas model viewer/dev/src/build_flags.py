"""What this BUILD includes. Rewritten by Tools/make_studio_release.py, which puts it back
afterwards, so the dev build is always the full one.

SERVERS -- the session browser and host panel (Tools/mp). OFF, and not because it is unfinished:
the server is its own program now -- `mini ninjas server\MiniNinjasServer.exe` (source beside it in
`mini ninjas server\src`): one file, its own window, nothing to install. A tool for editing mods has
no business starting and babysitting one. Hosting is: run that exe and press Start server. Joining is:
press C in the game and type `servers`, then `join 1`.
"""
SERVERS = False
