/// <reference path="../pb_data/types.d.ts" />
migrate((app) => {
  const routes = app.findCollectionByNameOrId("navigation_routes");

  routes.fields.add(new Field({
    name: "external_source",
    type: "text",
    max: 64,
  }));
  routes.fields.add(new Field({
    name: "external_id",
    type: "text",
    max: 255,
  }));
  routes.fields.add(new Field({
    name: "transport_mode",
    type: "text",
    max: 64,
  }));
  routes.fields.add(new Field({
    name: "external_metadata",
    type: "json",
  }));
  routes.indexes.push(
    "CREATE INDEX idx_navigation_routes_user_external ON navigation_routes (user, external_source, external_id)"
  );
  app.save(routes);

  const apiTokens = new Collection({
    name: "user_api_tokens",
    type: "base",
    fields: [
      {
        name: "user",
        type: "relation",
        required: true,
        collectionId: "_pb_users_auth_",
        cascadeDelete: true,
        maxSelect: 1,
      },
      {
        name: "label",
        type: "text",
        required: true,
        max: 120,
      },
      {
        name: "scope",
        type: "text",
        required: true,
        max: 64,
      },
      {
        name: "token_hash",
        type: "text",
        required: true,
        max: 64,
      },
      {
        name: "token_prefix",
        type: "text",
        required: true,
        max: 24,
      },
      {
        name: "last_used_at",
        type: "date",
      },
      {
        name: "revoked_at",
        type: "date",
      },
    ],
    indexes: [
      "CREATE UNIQUE INDEX idx_user_api_tokens_hash ON user_api_tokens (token_hash)",
      "CREATE INDEX idx_user_api_tokens_user ON user_api_tokens (user)",
    ],
    listRule: "",
    viewRule: "",
    createRule: "",
    updateRule: "",
    deleteRule: "",
  });

  app.save(apiTokens);
}, (app) => {
  try {
    const apiTokens = app.findCollectionByNameOrId("user_api_tokens");
    app.delete(apiTokens);
  } catch (e) {}

  const routes = app.findCollectionByNameOrId("navigation_routes");
  routes.indexes = routes.indexes.filter(
    (index) => !index.includes("idx_navigation_routes_user_external")
  );
  routes.fields.removeByName("external_metadata");
  routes.fields.removeByName("transport_mode");
  routes.fields.removeByName("external_id");
  routes.fields.removeByName("external_source");
  app.save(routes);
});
