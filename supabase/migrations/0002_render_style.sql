-- Which look (config/styles.yaml) the current render has. null = rendered before styles existed.
alter table clips add column if not exists render_style text;
