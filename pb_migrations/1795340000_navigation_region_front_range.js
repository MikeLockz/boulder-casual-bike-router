/// <reference path="../pb_data/types.d.ts" />
migrate((app) => {
  const collection = app.findCollectionByNameOrId("navigation_routes");
  const field = collection.fields.getByName("region");
  if (field && Array.isArray(field.values) && !field.values.includes("front_range")) {
    field.values = [...field.values, "front_range"];
    app.save(collection);
  }
}, (app) => {
  const collection = app.findCollectionByNameOrId("navigation_routes");
  const field = collection.fields.getByName("region");
  if (field && Array.isArray(field.values)) {
    field.values = field.values.filter((value) => value !== "front_range");
    app.save(collection);
  }
});
