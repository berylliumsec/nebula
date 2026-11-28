# Nebula UI icons

The generated registry replaces production Lucide glyphs with the curated Phosphor 2.1.1 mappings from `nebula-icon-pack.zip`. Nebula's Quiet Lens brand mark, favicon, and operating-system app icons are maintained separately from this registry.

Regenerate from the repository root with `node scripts/import_icon_pack.mjs <extracted-pack-directory>`; it writes `ui/src/icons/generated.tsx`. The importer verifies every SVG against the pack's `SHA256SUMS.txt` before writing code. Phosphor is MIT licensed; see `LICENSE-Phosphor.txt`.
