"""Capitals in the film's own language.

``str.upper`` follows English: a Turkish title in capitals came out as BIZIM
and KENDI where Turkish writes BİZİM and KENDİ (ticket #3664, p6942). The
renderer says which language the footage speaks (``speak``), and every place
that sets words in capitals or small letters asks here. Only Turkish and
Azerbaijani pair i with İ and ı with I; for every other language these are
``str.upper`` and ``str.lower``.
"""
import os
from contextvars import ContextVar

DOTTED = frozenset(("tr", "az"))
ENV = "VALMERA_TEXT_LANG"          # a child process inherits the language
_LANG = ContextVar("text_language", default=None)


def speak(index):
    """Take the text language from a footage index. An empty index says
    nothing about the film and changes nothing."""
    if isinstance(index, dict) and index:
        _LANG.set(str(index.get("language") or "").split("-")[0].lower())


def dotted():
    """"tr" or "az" when the film's capitals keep the dot, else None."""
    lang = _LANG.get()
    if lang is None:
        lang = os.environ.get(ENV) or ""
    return lang if lang in DOTTED else None


def upper(text):
    return (text.replace("i", "İ") if dotted() else text).upper()


def lower(text):
    return (text.replace("İ", "i").replace("I", "ı") if dotted()
            else text).lower()


def page_script(lang):
    """Give a page's own toUpperCase and toLowerCase the film's language
    (CSS text-transform reads the document's lang attribute)."""
    return ("<script>for(const[k,l]of[['toUpperCase','toLocaleUpperCase'],"
            "['toLowerCase','toLocaleLowerCase']])String.prototype[k]="
            f"function(){{return this[l]('{lang}')}};</script>")
