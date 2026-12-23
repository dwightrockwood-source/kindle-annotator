from setuptools import setup

setup(
    app=["kindle_annotator.py"],
    options={"py2app": {
        "iconfile": "assets/KindleAnnotator.icns",
        "resources": ["assets/MenuBarTemplate.png", "assets/MenuBarTemplate_1x.png"],
        "plist": {
            "CFBundleName": "Kindle Annotator",
            "CFBundleDisplayName": "Kindle Annotator",
            "CFBundleIdentifier": "local.kindle-annotator",   # DO NOT CHANGE: macOS permissions are tied to this
            "CFBundleShortVersionString": "1.1.0",
            "CFBundleVersion": "1.1.0",
            "LSUIElement": False,  # normal app with Dock icon + window (menu-bar icon too)
            "NSAppleEventsUsageDescription": "Kindle Annotator controls Kindle to turn pages.",
        },
        "excludes": ["tkinter", "turtle", "idlelib"],
        "packages": ["certifi", "rumps", "anthropic", "Vision", "Quartz", "AppKit", "Foundation", "objc", "ApplicationServices"],
    }},
    setup_requires=["py2app"],
)
