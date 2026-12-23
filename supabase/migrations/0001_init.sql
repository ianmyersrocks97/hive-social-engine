-- Runs unchanged on Supabase and on the local pgvector container.
create extension if not exists vector;

create table if not exists media_assets (
  asset_id     text primary key,              -- first 16 hex of sha256
  sha256       text not null unique,
  channel      text not null,
  source_name  text not null,
  duration_ms  bigint not null check (duration_ms > 0),
  local_path   text,                           -- null once evicted
  cloud_uri    text,                           -- set only after a verified upload
  markers      jsonb not null default '[]',    -- [{"t_ms":int,"tag":str}]
  status       text not null default 'new'
               check (status in ('new','cutting','cut','failed','archived','evicted')),
  error        text,
  created_at   timestamptz not null default now()
);

create table if not exists clips (
  clip_id      text primary key,              -- {asset_id}-{start_ms}-{end_ms}
  asset_id     text not null references media_assets on delete cascade,
  start_ms     bigint not null,
  end_ms       bigint not null check (end_ms > start_ms),
  hook_score   real not null,                 -- 0..1
  pacing_score real not null,                 -- 0..1
  final_score  real not null,                 -- weighted, see scoring_weights.yaml
  features     jsonb not null default '{}',   -- every 0..1 feature that fed final_score
  tags         jsonb not null default '[]',   -- e.g. ["character:DJ_Scratch","pacing:fast"]
  title        text not null,
  platform_fit jsonb not null default '{}',   -- {"tiktok":0.8,...}
  transcript   text not null default '',
  hook_text    text not null default '',      -- first 5 s of speech
  otio_path    text,
  render_path  text,
  render_lane  text check (render_lane in ('fast','studio')),
  copy         jsonb not null default '{}',   -- {"youtube":{"title":..,"body":..},...}
  status       text not null default 'candidate'
               check (status in ('candidate','rendered','pending','approved','scheduled','rejected','failed')),
  created_at   timestamptz not null default now()
);
create index if not exists clips_asset on clips(asset_id);

create table if not exists published_posts (
  post_id          bigserial primary key,
  clip_id          text not null references clips on delete cascade,
  platform         text not null,
  integration_id   text,
  postiz_post_id   text unique,
  platform_post_id text,
  caption_variant  text not null default 'a',
  caption          text not null,
  render_lane      text,
  status           text not null default 'submitting'
                   check (status in ('submitting','draft','scheduled','published','uncertain','failed','manual')),
  scheduled_at     timestamptz,
  published_at     timestamptz,
  created_at       timestamptz not null default now(),
  unique (clip_id, platform)                  -- one post per clip per platform, enforced before submit
);

create table if not exists engagement_snapshots (
  snapshot_id   bigserial primary key,
  post_id       bigint not null references published_posts on delete cascade,
  horizon       text not null check (horizon in ('1h','24h','7d','30d')),
  captured_at   timestamptz not null default now(),
  views         bigint,                       -- null = platform does not report it, never 0
  avg_view_s    real,
  hold_3s_rate  real,
  likes         bigint,
  shares        bigint,
  comments      bigint,
  link_clicks   bigint,
  source        text not null,
  unique (post_id, horizon)
);

create table if not exists clip_embeddings (
  clip_id    text primary key references clips on delete cascade,
  model      text not null,
  hook_text  text not null,
  tags       jsonb not null default '[]',
  embedding  vector(768) not null,
  created_at timestamptz not null default now()
);
create index if not exists clip_embeddings_hnsw on clip_embeddings using hnsw (embedding vector_cosine_ops);

-- Supabase exposes public tables over its REST API: RLS on with no policy = owner/service role only.
alter table media_assets enable row level security;
alter table clips enable row level security;
alter table published_posts enable row level security;
alter table engagement_snapshots enable row level security;
alter table clip_embeddings enable row level security;
