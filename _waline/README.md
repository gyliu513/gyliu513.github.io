# Blog comment server (Waline)

Source of the Vercel project `blog-comments` (https://blog-comments-guangya-lius-projects.vercel.app),
which serves comments for this blog. Jekyll ignores this folder (leading underscore).

- Storage: Neon Postgres `blog-comments-db`, connected through the Vercel Marketplace
  (it injects the `POSTGRES_*` variables Waline reads). `index.js` creates the
  `wl_comment`, `wl_counter` and `wl_users` tables on first start if missing.
- Other env vars: `SITE_NAME`, `SITE_URL`, `SECURE_DOMAINS`, `DISABLE_USERAGENT`.
- Admin: https://blog-comments-guangya-lius-projects.vercel.app/ui (the first registered account is the admin).
- Deploy: this folder is not linked to Git; redeploy with `npx vercel deploy --prod`
  from here, linked to the `blog-comments` project.
- Runtime: Node 22.x with Fluid compute off. Vercel's function loader cannot
  `require()` ES modules, which Waline 1.45 and some of its dependencies do, so
  `fix-esm.cjs` runs after `npm install` and rewrites every ESM-only package in
  `node_modules` to CommonJS.
