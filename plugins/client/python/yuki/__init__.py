"""Yuki application package."""

# The env package ships a `yuki` of its own. Search both when they are installed in separate places.
__path__ = __import__("pkgutil").extend_path(__path__, __name__)
__version__ = "4.2.1"
