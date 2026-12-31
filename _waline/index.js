// Waline comment server for https://gyliu513.github.io
// Creates the Waline tables on first start (idempotent), then serves the API.
const { Pool } = require('pg');
const Application = require('@waline/vercel');

const SCHEMA = "\nCREATE SEQUENCE IF NOT EXISTS wl_comment_seq;\n\nCREATE TABLE IF NOT EXISTS wl_comment (\n  id int check (id > 0) NOT NULL DEFAULT NEXTVAL ('wl_comment_seq'),\n  user_id int DEFAULT NULL,\n  comment text,\n  anchor text,\n  insertedAt timestamp(0) without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,\n  ip varchar(100) DEFAULT '',\n  link varchar(255) DEFAULT NULL,\n  mail varchar(255) DEFAULT NULL,\n  nick varchar(255) DEFAULT NULL,\n  pid int DEFAULT NULL,\n  rid int DEFAULT NULL,\n  sticky numeric DEFAULT NULL,\n  status varchar(50) NOT NULL DEFAULT '',\n  \"like\" int DEFAULT NULL,\n  ua text,\n  url varchar(255) DEFAULT NULL,\n  createdAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  updatedAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  PRIMARY KEY (id)\n) ;\n\nCREATE INDEX IF NOT EXISTS idx_comment_rid_url_status ON wl_comment (rid, url, status);\n\n\nCREATE SEQUENCE IF NOT EXISTS wl_counter_seq;\n\nCREATE TABLE IF NOT EXISTS wl_counter (\n  id int check (id > 0) NOT NULL DEFAULT NEXTVAL ('wl_counter_seq'),\n  time int DEFAULT NULL,\n  reaction0 int DEFAULT NULL,\n  reaction1 int DEFAULT NULL,\n  reaction2 int DEFAULT NULL,\n  reaction3 int DEFAULT NULL,\n  reaction4 int DEFAULT NULL,\n  reaction5 int DEFAULT NULL,\n  reaction6 int DEFAULT NULL,\n  reaction7 int DEFAULT NULL,\n  reaction8 int DEFAULT NULL,\n  url varchar(255) NOT NULL DEFAULT '',\n  createdAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  updatedAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  PRIMARY KEY (id)\n) ;\n\n\nCREATE SEQUENCE IF NOT EXISTS wl_users_seq;\n\nCREATE TABLE IF NOT EXISTS wl_users (\n  id int check (id > 0) NOT NULL DEFAULT NEXTVAL ('wl_users_seq'),\n  display_name varchar(255) NOT NULL DEFAULT '',\n  email varchar(255) NOT NULL DEFAULT '',\n  password varchar(255) NOT NULL DEFAULT '',\n  type varchar(50) NOT NULL DEFAULT '',\n  label varchar(255) DEFAULT NULL,\n  url varchar(255) DEFAULT NULL,\n  avatar text DEFAULT NULL,\n  github varchar(255) DEFAULT NULL,\n  twitter varchar(255) DEFAULT NULL,\n  facebook varchar(255) DEFAULT NULL,\n  google varchar(255) DEFAULT NULL,\n  weibo varchar(255) DEFAULT NULL,\n  qq varchar(255) DEFAULT NULL,\n  oidc varchar(255) DEFAULT NULL,\n  huawei varchar(255) DEFAULT NULL,\n  \"2fa\" varchar(32) DEFAULT NULL,\n  createdAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  updatedAt timestamp(0) without time zone NULL DEFAULT CURRENT_TIMESTAMP,\n  PRIMARY KEY (id)\n) ;\n";

const app = Application({ plugins: [] });

let schemaReady = null;
function ensureSchema() {
  if (!schemaReady) {
    const pool = new Pool({
      connectionString: process.env.POSTGRES_URL,
      ssl: { rejectUnauthorized: false },
      max: 1,
    });
    schemaReady = pool
      .query(SCHEMA)
      .finally(() => pool.end())
      .catch((err) => {
        schemaReady = null; // retry on next request
        console.error('waline schema init failed:', err.message);
      });
  }
  return schemaReady;
}

module.exports = async (req, res) => {
  await ensureSchema();
  return app(req, res);
};
