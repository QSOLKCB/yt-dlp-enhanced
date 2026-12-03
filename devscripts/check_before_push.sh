#!/bin/sh

py -m ruff check --fix
py -m autopep8 -r -d -a yt_dlp/
