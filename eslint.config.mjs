import globals from "globals";

export default [
  {
    files: ["**/*.js", "**/*.cjs"],
    languageOptions: { ecmaVersion: 2022, sourceType: "commonjs", globals: { ...globals.node, ...globals.browser } },
    rules: {
      "no-undef": "error",
      "no-unreachable": "error",
      "no-redeclare": "error",
      "no-func-assign": "error",
      "no-const-assign": "error",
      "no-dupe-args": "error",
      "no-dupe-keys": "error",
      "no-duplicate-case": "error",
      "no-async-promise-executor": "error",
      "no-unsafe-finally": "error",
      "no-unsafe-optional-chaining": "error",
      "valid-typeof": "error"
    }
  },
  {
    files: ["static/*.js"],
    languageOptions: { sourceType: "script", globals: Object.fromEntries(Object.keys(globals.node)
      .filter(name => !(name in globals.browser)).map(name => [name, "off"])) }
  }
];
