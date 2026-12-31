---
layout: page
title: Archive
permalink: /archive/
sidebar: false
---
{%- assign date_format = site.minima.date_format | default: "%b %-d, %Y" -%}
{%- assign years = site.posts | group_by_exp: "post", "post.date | date: '%Y'" -%}
<div class="home archive">
<p class="archive-count">{{ site.posts | size }} posts. Subscribe with <a href="{{ '/feed.xml' | relative_url }}">RSS</a>.</p>
{%- for year in years %}
<section class="archive-year" aria-labelledby="year-{{ year.name }}">
  <h2 class="home-section-title" id="year-{{ year.name }}">{{ year.name }}</h2>
  <ul class="post-index post-index-compact">
    {%- for post in year.items %}
    <li class="post-index-item">
      <time class="post-index-date" datetime="{{ post.date | date_to_xmlschema }}">{{ post.date | date: date_format }}</time>
      <a class="post-index-title" href="{{ post.url | relative_url }}">{{ post.title | escape }}</a>
    </li>
    {%- endfor %}
  </ul>
</section>
{%- endfor %}
</div>
