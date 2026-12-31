# Share cards (Open Graph / Twitter)

GitHub Pages builds this site without custom plugins, so the 1200x630 share
card for each post is rendered here and committed under `images/og/`.
`_includes/og-image.html` picks the card for the current page and falls back
to `images/og/default.png`.

## Run

```sh
pip install Pillow PyYAML          # once
python3 scripts/og/make_og_images.py --only-missing   # after adding a post
python3 scripts/og/make_og_images.py                  # re-render every card
python3 scripts/og/make_og_images.py --list           # show url -> card file
```

Then commit the new files in `images/og/`.

- Reads only `_posts/`. A card is rewritten only when its bytes change.
- The card file name is the post URL with `.html` dropped and `/` turned into
  `-`, e.g. `/llm-d-series/m07-predicted-latency-routing/` ->
  `llm-d-series-m07-predicted-latency-routing.png`.
- Rerun without `--only-missing` after changing a post's title, date,
  categories or permalink. The script notes cards that no longer match a post;
  delete those by hand.
- Date URLs use the build time zone. GitHub Pages builds in UTC, which is the
  default (`--tz`). A local build uses the machine's zone unless `_config.yml`
  sets `timezone:`, so late-evening posts can land on another day locally and
  show the default card there.
- Fonts: Inter Bold and Medium from the official release. Pass `--font-dir`
  or set `OG_FONT_DIR`; otherwise the script downloads Inter once into
  `~/.cache/og-fonts`. Fonts are never stored in the repo.
