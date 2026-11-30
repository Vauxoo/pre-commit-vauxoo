import {createRequire} from "node:module";
import path from "node:path";

// pre-commit puts the dependencies of a node hook in NODE_PATH, and an ES module ignores NODE_PATH
// eslint-disable-next-line no-process-env
const nodePath = (process.env.NODE_PATH || "").split(path.delimiter).filter(Boolean)[0] || process.cwd();
const security = createRequire(path.join(nodePath, "noop.js"))("eslint-plugin-security");

export default [
    {
        files: ["**/*.js", "**/*.mjs", "**/*.cjs"],
        plugins: {security},
        languageOptions: {ecmaVersion: 2022, sourceType: "module"},
        // Only the security rules are reported: the eslint hook of the project already covers the rest
        linterOptions: {reportUnusedDisableDirectives: "off"},
        rules: {
            ...Object.fromEntries(Object.keys(security.rules).map((rule) => [`security/${rule}`, "warn"])),
            // Matches almost every obj[key]: 388 warnings over 50 projects, none a defect
            "security/detect-object-injection": "off",
            // Fires on every Node script that builds a path on purpose, and this hook lints browser code
            "security/detect-non-literal-fs-filename": "off",
        },
    },
];
