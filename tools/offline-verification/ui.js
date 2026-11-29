// Drive the packaged BabelFishR window through macOS accessibility (System
// Events), as an operator's clicks would. Run with:
//   osascript -l JavaScript ui.js PID dump
//   osascript -l JavaScript ui.js PID press PATTERN [SECONDS] [ACTIONS]
//   osascript -l JavaScript ui.js PID keys DOWN_COUNT     (arrow down N, Return)
//   osascript -l JavaScript ui.js PID find PATTERN
//   osascript -l JavaScript ui.js PID where PATTERN       (prints "X Y", its centre)
//   osascript -l JavaScript ui.js PID cgclick X Y         (a CoreGraphics mouse click)
//   osascript -l JavaScript ui.js PID escape
//   osascript -l JavaScript ui.js PID windows             (window titles: quick)
//   osascript -l JavaScript ui.js PID geom                ("title|subrole|x|y|w|h" each)
//   osascript -l JavaScript ui.js PID scroll X Y LINES    (scroll-wheel event at X,Y)
//   osascript -l JavaScript ui.js PID hit X Y             (what is really under X,Y)
//   osascript -l JavaScript ui.js PID dialog-has PATTERN  (search windows other than the main one)
//   osascript -l JavaScript ui.js PID press-in WINDOW BUTTON [ACTIONS]  (search one window)
// PATTERN is a case-insensitive regular expression matched against each
// element's name, title, description and value. Every line printed is
// evidence: what was found, what was pressed, or why not. ACTIONS is a
// comma-separated preference (default AXPress,AXShowMenu,AXPick). A press
// that opens a Qt menu or dialog may not return until it closes, so the
// caller runs this with its own time limit. Exit status 1
// (an exception) when the element was not found or the action failed - for
// example when this process may not use accessibility on this machine.

function attr(el, name) {
    try { const v = el[name](); return v === null || v === undefined ? "" : String(v); }
    catch (e) { return ""; }
}

function describe(el) {
    return [attr(el, "role"), attr(el, "name"), attr(el, "title"),
            attr(el, "description"), attr(el, "value")].join(" | ");
}

function elements(proc) {
    let all = [];
    try { all = proc.entireContents(); } catch (e) { all = []; }
    if (all.length) return all;
    proc.windows().forEach(w => { all.push(w); all = all.concat(w.entireContents()); });
    return all;
}

function find(proc, pattern) {
    const re = new RegExp(pattern, "i");
    return elements(proc).filter(el => ["name", "title", "description", "value"]
        .some(k => re.test(attr(el, k))));
}

function press(el, order) {
    const names = el.actions().map(a => attr(a, "name"));
    for (const wanted of order) {
        if (names.indexOf(wanted) >= 0) {
            el.actions.byName(wanted).perform();
            return wanted;
        }
    }
    el.click();
    return "click";
}

function run(argv) {
    const pid = parseInt(argv[0], 10), command = argv[1];
    const se = Application("System Events");
    const matches = se.processes.whose({unixId: pid});
    if (matches.length === 0) throw new Error("no process with pid " + pid);
    const proc = matches[0];
    if (command === "dump") {
        const out = ["windows: " + proc.windows().map(w => attr(w, "name")).join(" ; ")];
        elements(proc).forEach(el => out.push(describe(el)));
        return out.join("\n");
    }
    if (command === "find") {
        return find(proc, argv[2]).map(describe).join("\n");
    }
    if (command === "where") {
        const found = find(proc, argv[2]);
        if (!found.length) throw new Error("nothing matches /" + argv[2] + "/");
        if (!proc.frontmost()) { proc.frontmost = true; delay(0.5); }
        let at, size;
        try { at = found[0].position(); size = found[0].size(); }
        catch (e) {
            at = found[0].attributes.byName("AXPosition").value();
            size = found[0].attributes.byName("AXSize").value();
        }
        console.log("element: " + describe(found[0]) + " at " + at + " size " + size);
        return Math.round(at[0] + size[0] / 2) + " " + Math.round(at[1] + size[1] / 2);
    }
    if (command === "cgclick") {
        ObjC.import("CoreGraphics");
        const point = {x: parseFloat(argv[2]), y: parseFloat(argv[3])};
        for (const kind of [$.kCGEventMouseMoved, $.kCGEventLeftMouseDown, $.kCGEventLeftMouseUp]) {
            const event = $.CGEventCreateMouseEvent($(), kind, point, $.kCGMouseButtonLeft);
            $.CGEventPost($.kCGHIDEventTap, event);
            delay(0.08);
        }
        return "posted a mouse click at " + argv[2] + "," + argv[3];
    }
    if (command === "windows") {      // "title | subrole" for each window
        return proc.windows().map(w => attr(w, "name") + " | " + attr(w, "subrole")).join("\n");
    }
    if (command === "scroll") {
        ObjC.import("CoreGraphics");
        const event = $.CGEventCreateScrollWheelEvent2($(), $.kCGScrollEventUnitLine, 1,
                                                       parseInt(argv[4], 10), 0, 0);
        $.CGEventSetLocation(event, {x: parseFloat(argv[2]), y: parseFloat(argv[3])});
        $.CGEventPost($.kCGHIDEventTap, event);
        return "scrolled " + argv[4] + " lines at " + argv[2] + "," + argv[3];
    }
    if (command === "hit") {
        // Ask macOS which accessibility element is at this point - the
        // element a click there would reach, clipping and overlaps included.
        ObjC.import("ApplicationServices");
        const app = $.AXUIElementCreateApplication(pid);
        const found = Ref();
        const err = $.AXUIElementCopyElementAtPosition(app, parseFloat(argv[2]),
                                                       parseFloat(argv[3]), found);
        if (err !== 0) throw new Error("no element at that point (AXError " + err + ")");
        const read = name => {
            const value = Ref();
            if ($.AXUIElementCopyAttributeValue(found[0], $(name), value) !== 0) return "";
            try {
                const object = ObjC.castRefToObject(value[0]);
                return object.js !== undefined ? String(object.js) : String(ObjC.unwrap(object));
            } catch (e) { return ""; }
        };
        return ["AXRole", "AXTitle", "AXDescription", "AXValue"].map(read).join(" | ");
    }
    if (command === "geom") {
        return proc.windows().map(w => {
            let at = [0, 0], size = [0, 0];
            try { at = w.position(); size = w.size(); } catch (e) {}
            return [attr(w, "name"), attr(w, "subrole"), at[0], at[1], size[0], size[1]].join("|");
        }).join("\n");
    }
    if (command === "dialog-has") {
        const re = new RegExp(argv[2], "i"), out = [];
        proc.windows().forEach(w => {
            if (attr(w, "subrole") === "AXStandardWindow") return;   // the main window
            w.entireContents().forEach(el => {
                if (["name", "title", "description", "value"].some(k => re.test(attr(el, k))))
                    out.push(attr(w, "name") + " | " + attr(w, "subrole") + " :: " + describe(el));
            });
        });
        return out.join("\n");
    }
    if (command === "press-in") {
        const wre = new RegExp(argv[2], "i"), bre = new RegExp(argv[3], "i");
        const win = proc.windows().filter(w =>
            wre.test(attr(w, "name") + " | " + attr(w, "subrole")))[0];
        if (!win) throw new Error("no window matches /" + argv[2] + "/");
        const button = win.entireContents().filter(el => /button/i.test(attr(el, "role")) &&
            ["name", "title", "description"].some(k => bre.test(attr(el, k))))[0];
        if (!button) throw new Error("no button matches /" + argv[3] + "/ in " + attr(win, "name"));
        console.log("pressing: " + describe(button) + " in " + attr(win, "name"));
        return "pressed (" + press(button, (argv[4] || "AXPress").split(",")) + ")";
    }
    if (command === "escape") {
        se.keyCode(53);
        return "pressed Escape";
    }
    if (command === "keys") {
        // Keys go to the frontmost application: say which one that was, and
        // bring BabelFishR forward only if it was not (activating it while
        // its pop-up menu is open could close the menu).
        const front = se.processes.whose({frontmost: true});
        const was = front.length ? attr(front[0], "name") + ":" + attr(front[0], "unixId") : "?";
        if (!proc.frontmost()) { proc.frontmost = true; delay(0.5); }
        for (let i = 0; i < parseInt(argv[2], 10); i++) { se.keyCode(125); delay(0.2); }
        se.keyCode(36);
        return "frontmost was " + was + "; pressed Down x" + argv[2] + " and Return";
    }
    if (command === "press") {
        const until = Date.now() + 1000 * parseFloat(argv[3] || "15");
        while (true) {
            const found = find(proc, argv[2]).filter(el =>
                /button|menuitem|checkbox|radio/i.test(attr(el, "role")));
            if (found.length) {
                const order = (argv[4] || "AXPress,AXShowMenu,AXPick").split(",");
                console.log("pressing: " + describe(found[0]) + " ; actions: " +
                            found[0].actions().map(a => attr(a, "name")).join(","));
                const how = press(found[0], order);
                return "pressed (" + how + "): " + describe(found[0]);
            }
            if (Date.now() > until) throw new Error("nothing to press matches /" + argv[2] + "/");
            delay(0.5);
        }
    }
    throw new Error("unknown command " + command);
}
