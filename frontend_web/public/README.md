# Public assets

This folder is intentionally empty of images. The original project showed a decorative photograph/illustration (`travel-table.webp`) behind the sign-in page and the trips dashboard; its publication rights could not be established, so it is **not** included and nothing references it.

The sign-in/register background (`.auth-backdrop`) and the dashboard hero panel (`.dashboard-hero-art`) are now drawn with CSS gradients only, using the existing green, cream and gold palette (see `src/styles/index.css`). To use a photograph again, add an image you own or are licensed to use, restore an `<img>` in `src/features/auth/page.tsx` and `src/features/trips/dashboard.tsx`, and record its source and licence in `NOTICE.md`.
