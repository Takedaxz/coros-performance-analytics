# iOS development

Before mobile builds, simulator tests, iPhone installation, Xcode maintenance,
or developer-storage cleanup, read [mobile/XCODE_STORAGE.md](mobile/XCODE_STORAGE.md)
and follow its AI build workflow. Xcode and simulator data use the external TKDX
SSD through an encrypted disk image; the local launcher owns storage validation
and build locations.

Use the existing iPhone simulator by default. Installation on a physical iPhone
requires an explicit user request. Preserve existing simulator and app data.
