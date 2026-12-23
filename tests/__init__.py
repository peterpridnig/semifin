# pytest package marker: prepend-import walks up to this dir's parent
# (.wt/config) so `skills.semifin.*`/`src.*` resolve to THIS worktree —
# never the parent workspace checkout (/home/peter/ai/semifin), which
# pytest's rootdir sys.path entry would otherwise reach first.
