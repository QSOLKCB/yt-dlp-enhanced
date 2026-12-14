#!/bin/bash

EXIT=0

echo "Helper to git cherry-pick from other repositories"

while true
	do echo -n "Paste repo link (will trim for you, 'x'/[ENTER] no change): "
	read X
	if [[ "$X" != "x" && "$X" != "X" && ! -z "$X" ]]
		then X="${X/yt-dlp*/yt-dlp}"
		echo -e "\nUsing repo: $X"
		git remote remove temp 2>/dev/null
		git remote add temp "$X" || exit 1
		git fetch --depth=30 temp || exit 1
	fi
	while true
		do
		echo "Paste hash, [G]it status, [S]hell, [C]ont/[A]bort pick, [N]ew src, [O]neline hist, [T]ag base, [X] stop"
		read -r X
		[ -z "$X" ] && continue
		[[ "$X" = "x" || "$X" = "X"  ]] && EXIT=1 && break
		if [[ "$X" = "g" || "$X" = "g" ]]; then git status; continue; fi
		if [[ "$X" = "c" || "$X" = "C" ]]; then echo "Continuing cherry-pick"; git cherry-pick --continue; continue; fi
		if [[ "$X" = "a" || "$X" = "A" ]]; then echo "Aborting cherry-pick"; git cherry-pick --abort; continue; fi
		if [[ "$X" = "s" || "$X" = "S" ]]; then bash; echo "Resuming cherry-pick helper"; continue; fi
		if [[ "$X" = "o" || "$X" = "O" ]]; then git log --oneline -n 20 upstream; continue; fi
		if [[ "$X" = "t" || "$X" = "T" ]]; then git tag -d upstream-base; git tag upstream-base upstream; continue; fi
		[[ "$X" = "n" || "$X" = "N" ]] && echo -e "\nStarting new pick session\n" && break
		git cherry-pick $X
	done
	[ $EXIT -eq 1 ] && break
done
echo "Exiting."
