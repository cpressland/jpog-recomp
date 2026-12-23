#!/bin/sh
# Put files on a tag's release, making the release if no other workflow has.
# The Mac's (release.yml) and the AppImages' (appimage.yml) each run this when
# their build is done, in either order, so neither waits for the other: a day
# with no Mac runner still releases for Linux.
#
#   GITHUB_REF_NAME=v1.2.3 app/publish.sh [--latest] TITLE FILE...
#
# The release is made without GitHub's "latest" mark, and --latest, the Mac's,
# gives it once its files are up. The app's updates (appcast.xml) and
# install.sh are fetched from releases/latest/download, so a release without
# them must not be the latest. An older tag, built again, does not take the
# mark back.
set -eu
latest=
if [ "$1" = --latest ]; then latest=1; shift; fi
title=$1; shift
tag=$GITHUB_REF_NAME
gh release view "$tag" >/dev/null 2>&1 ||
  gh release create "$tag" --verify-tag --title "$title" --generate-notes --latest=false ||
  gh release view "$tag" >/dev/null               # made by the other one meanwhile
gh release upload "$tag" --clobber "$@"
[ -n "$latest" ] || exit 0
newest=$(git tag --list 'v[0-9]*' --sort=-v:refname | head -1)
if [ -z "$newest" ] || [ "$newest" = "$tag" ]; then      # none: a checkout without tags
  gh release edit "$tag" --latest
else
  echo "$newest is newer than $tag: not marked latest"
fi
