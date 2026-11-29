#!/bin/sh

py -m ruff check
py -m autopep8 -r -d -a yt_dlp/
