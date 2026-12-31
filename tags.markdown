---
layout: page
title: Tags
permalink: /tags/
sidebar: false
---
{%- comment -%}
  Every tag with its post count, then one section per tag, sorted by name (case-insensitive).
  A section's id is tag | slugify, which is what the tag chips on the home page link to.
  Tags that differ only in case or punctuation ("MCP" and "mcp") share a slug, so they are
  merged into one entry and one section, shown under the first spelling in sort order.
{%- endcomment -%}
{%- assign date_format = site.minima.date_format | default: "%b %-d, %Y" -%}
{%- assign tag_names = "" | split: "" -%}
{%- for t in site.tags -%}
  {%- assign tag_names = tag_names | push: t[0] -%}
{%- endfor -%}
{%- assign tag_names = tag_names | sort_natural -%}
{%- assign seen = "|" -%}
{%- assign entries = "" | split: "" -%}
{%- for name in tag_names -%}
  {%- assign slug = name | slugify -%}
  {%- assign key = "|" | append: slug | append: "|" -%}
  {%- unless seen contains key -%}
    {%- assign seen = seen | append: slug | append: "|" -%}
    {%- assign entries = entries | push: name -%}
  {%- endunless -%}
{%- endfor -%}
<div class="home tags-page">
<p class="archive-count">{{ entries | size }} tags across {{ site.posts | size }} posts. See also the <a href="{{ '/archive/' | relative_url }}">archive</a>.</p>
{%- capture sections -%}
{%- assign cloud = "" -%}
{%- for name in entries -%}
  {%- assign slug = name | slugify -%}
  {%- assign tag_posts = "" | split: "" -%}
  {%- for other in tag_names -%}
    {%- assign other_slug = other | slugify -%}
    {%- if other_slug == slug -%}{%- assign tag_posts = tag_posts | concat: site.tags[other] -%}{%- endif -%}
  {%- endfor -%}
  {%- assign tag_posts = tag_posts | uniq | sort: "date" | reverse -%}
  {%- capture chip -%}<li><a class="tag-chip" href="#{{ slug }}">{{ name | escape }}<span class="tag-count">{{ tag_posts | size }}</span></a></li>{%- endcapture -%}
  {%- assign cloud = cloud | append: chip %}
<section class="tag-section" id="{{ slug }}" aria-labelledby="tag-{{ slug }}">
  <h2 class="home-section-title" id="tag-{{ slug }}">{{ name | escape }} <span class="tag-count">{{ tag_posts | size }}</span></h2>
  <ul class="post-index post-index-compact">
    {%- for post in tag_posts %}
    <li class="post-index-item">
      <time class="post-index-date" datetime="{{ post.date | date_to_xmlschema }}">{{ post.date | date: date_format }}</time>
      <a class="post-index-title" href="{{ post.url | relative_url }}">{{ post.title | escape }}</a>
    </li>
    {%- endfor %}
  </ul>
</section>
{%- endfor -%}
{%- endcapture %}
<ul class="tags-cloud" aria-label="All tags">{{ cloud }}</ul>
{{ sections }}
</div>
