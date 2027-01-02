/* The living city of Night Shift, for the element with br-living. It needs breadly.css.
   Every few seconds a few small things change, in a few steps, and in between nothing runs at all. That is why it is a
   script: with a CSS animation the browser works on every frame, also while the animation holds still. */
(() => {
  "use strict";
  const DATA = {"width":2560,"height":160,"water":112,"roofs":40,"tints":["#dfe6ff","#ffe3c2","#a9e8f5","#ffc4dc"],"tiles":[[551,653,[[131,390,2],[252,271,0],[256,67,0],[212,12,0],[284,642,3],[422,468,0],[433,20,0],[291,425,0],[155,61,3],[204,475,2],[447,11,1],[404,269,0],[117,186,1],[441,632,1],[166,475,3],[541,340,0],[429,252,1],[276,19,2],[59,388,0],[500,570,0],[280,197,0],[428,482,0],[251,234,0],[383,649,0],[347,521,1],[305,133,0],[39,480,0],[164,632,1],[162,225,0],[470,468,2],[329,73,0],[189,294,0],[414,538,0],[524,392,1],[486,624,1],[365,582,1],[211,533,3],[489,510,0],[220,347,0],[473,424,0],[184,550,0],[143,69,0],[234,249,1],[128,510,1]]],[755,896,[[718,531,1],[610,173,2],[654,240,0],[501,286,0],[435,420,0],[531,465,0],[568,347,3],[491,638,0],[674,462,0],[739,685,0],[129,678,2],[633,656,2],[202,615,0],[566,237,1],[632,840,1],[3,211,0],[646,156,2],[312,799,1],[315,479,0],[285,13,0],[709,264,0],[86,89,0],[328,720,0],[270,774,1],[100,839,0],[49,841,1],[522,645,2],[500,467,2],[12,369,1],[472,506,2],[296,668,0],[631,392,0],[484,628,2],[714,500,0],[94,780,0],[350,34,1],[162,351,3],[496,8,0],[191,361,0],[81,740,2],[41,6,0],[262,385,3],[480,56,2],[528,770,0],[397,74,0],[252,743,1],[545,307,0],[588,556,0],[411,135,3],[224,362,2],[412,164,0],[135,171,0],[344,367,3],[144,623,3],[83,521,0],[626,469,1],[455,632,1],[22,569,0],[213,108,0],[421,138,1]]]],"colors":["#3a225f","#963077","#967c90","#966a58","#306da0","#b98b47","#1a1340","#1c90b7","#b93278","#b9a79f","#d09d3f","#d03479","#d0bea6","#17a3c3","#0c0920","#aea0ce","#dbafd3","#dbced9","#dbc4b9","#b0cae6","#e0c5a2","#7a6ea6","#a0cfe5","#e0a6c9","#e0d4d2","#e0c599","#e0a2c3","#e0d6cd","#99cfe3","#514980"],"windows":[[2,78,2,2,0,15],[97,78,1,1,1,16],[233,88,1,1,2,17],[382,41,1,1,3,18],[375,47,1,1,0,15],[379,53,1,1,3,18],[381,65,1,1,0,15],[386,77,1,1,3,18],[384,91,1,1,3,18],[392,49,1,1,0,15],[392,73,1,1,4,19],[392,97,1,1,0,15],[419,40,1,1,1,16],[478,49,1,1,0,15],[519,60,1,1,0,15],[577,74,1,1,1,16],[690,81,2,2,3,18],[788,96,2,2,3,18],[793,104,1,1,0,15],[799,63,1,1,2,17],[811,64,1,1,0,15],[840,69,1,1,0,15],[864,86,1,1,2,17],[912,85,1,1,4,19],[944,73,1,1,0,15],[988,63,1,1,0,15],[1038,92,1,1,3,18],[1102,74,1,1,0,15],[1102,92,1,1,2,17],[1159,59,1,1,1,16],[1147,79,1,1,0,15],[1272,36,1,1,4,19],[1320,42,1,1,0,15],[1364,66,1,1,3,18],[1454,73,1,1,3,18],[1509,80,1,1,4,19],[1647,91,1,1,3,18],[1713,50,2,2,3,18],[1807,97,2,2,0,15],[1822,81,1,1,4,19],[1838,76,1,1,1,16],[1842,82,1,1,0,15],[1898,70,1,1,3,18],[1902,74,1,1,0,15],[1931,71,1,1,0,15],[1971,71,1,1,1,16],[1974,77,1,1,0,15],[2001,64,1,1,0,15],[2040,61,1,1,2,17],[2111,50,1,1,0,15],[2114,58,1,1,3,18],[2182,51,1,1,3,18],[2179,67,1,1,3,18],[2333,71,1,1,3,18],[2340,77,1,1,3,18],[2393,105,1,1,0,15],[2451,83,1,1,4,19],[2465,81,1,1,1,16],[17,99,1,1,5,20],[26,88,1,1,5,20],[52,87,1,1,5,20],[66,82,1,1,5,20],[65,88,1,1,6,21],[66,94,1,1,6,21],[73,100,1,1,6,21],[81,89,1,1,7,22],[123,84,1,1,8,23],[133,97,1,1,9,24],[139,98,1,1,6,21],[153,83,1,1,9,24],[177,88,1,1,6,21],[182,92,1,1,6,21],[175,98,1,1,6,21],[209,78,1,1,5,20],[209,90,1,1,6,21],[246,76,1,1,6,21],[253,80,1,1,6,21],[246,88,1,1,7,22],[292,72,2,2,6,21],[307,69,1,1,6,21],[301,87,1,1,6,21],[301,105,1,1,9,24],[325,75,1,1,8,23],[340,90,1,1,6,21],[347,61,1,1,7,22],[372,66,1,1,9,24],[375,99,1,1,9,24],[405,77,1,1,9,24],[427,50,2,2,7,22],[459,59,1,1,9,24],[479,71,1,1,6,21],[526,68,1,1,5,20],[532,69,1,1,5,20],[551,74,1,1,5,20],[548,95,1,1,5,20],[596,78,1,1,6,21],[599,82,1,1,6,21],[582,88,1,1,6,21],[591,92,1,1,7,22],[598,96,1,1,6,21],[599,100,1,1,7,22],[619,87,1,1,6,21],[672,83,1,1,5,20],[685,89,1,1,6,21],[735,85,1,1,6,21],[755,85,1,1,9,24],[835,67,2,2,5,20],[844,62,1,1,5,20],[844,101,1,1,6,21],[927,64,1,1,5,20],[921,85,1,1,5,20],[1016,81,2,2,6,21],[1064,103,1,1,9,24],[1071,100,1,1,6,21],[1152,70,1,1,8,23],[1200,69,2,2,8,23],[1326,49,2,2,5,20],[1368,64,1,1,5,20],[1390,105,1,1,5,20],[1398,101,1,1,6,21],[1404,88,1,1,9,24],[1407,103,1,1,9,24],[1427,83,1,1,9,24],[1484,79,1,1,6,21],[1517,83,1,1,5,20],[1546,86,1,1,8,23],[1587,82,1,1,6,21],[1604,77,1,1,5,20],[1654,75,2,2,7,22],[1674,56,1,1,5,20],[1691,66,2,2,5,20],[1691,90,2,2,5,20],[1737,55,1,1,6,21],[1734,61,1,1,7,22],[1734,67,1,1,6,21],[1723,85,1,1,7,22],[1751,67,1,1,7,22],[1745,88,1,1,7,22],[1760,74,1,1,5,20],[1763,82,1,1,6,21],[1766,89,1,1,5,20],[1794,73,2,2,6,21],[1914,80,1,1,6,21],[1928,86,1,1,6,21],[1925,92,1,1,6,21],[1961,80,1,1,5,20],[1962,88,1,1,5,20],[2008,91,1,1,6,21],[2014,72,1,1,6,21],[2017,86,1,1,5,20],[2020,101,1,1,5,20],[2054,59,1,1,7,22],[2054,67,1,1,7,22],[2052,75,1,1,6,21],[2046,85,1,1,7,22],[2054,91,1,1,6,21],[2053,99,1,1,7,22],[2058,67,2,2,6,21],[2099,62,2,2,5,20],[2121,78,2,2,7,22],[2128,62,1,1,7,22],[2131,52,1,1,7,22],[2131,102,1,1,7,22],[2143,52,1,1,7,22],[2156,52,1,1,5,20],[2183,71,2,2,7,22],[2205,59,1,1,6,21],[2216,63,1,1,6,21],[2211,69,1,1,6,21],[2221,73,1,1,6,21],[2218,79,1,1,9,24],[2210,87,1,1,9,24],[2212,93,1,1,6,21],[2216,99,1,1,9,24],[2237,94,2,2,7,22],[2285,82,2,2,5,20],[2301,92,1,1,6,21],[2307,84,1,1,9,24],[2349,91,1,1,6,21],[2435,88,1,1,9,24],[2478,80,1,1,6,21],[2489,84,1,1,6,21],[2489,90,1,1,6,21],[2482,98,1,1,5,20],[2506,81,1,1,7,22],[7,90,1,1,10,25],[89,98,2,2,11,26],[105,93,1,1,10,25],[102,99,1,1,10,25],[123,91,2,2,12,27],[150,101,1,1,12,27],[197,91,1,1,13,28],[186,97,1,1,14,29],[194,103,1,1,14,29],[259,96,2,2,10,25],[277,94,1,1,14,29],[283,100,1,1,14,29],[363,85,2,2,14,29],[425,62,1,1,12,27],[418,72,1,1,12,27],[420,80,1,1,14,29],[420,90,1,1,14,29],[427,98,1,1,14,29],[433,75,1,1,12,27],[443,90,1,1,14,29],[450,71,1,1,14,29],[462,89,1,1,11,26],[465,86,1,1,11,26],[475,101,1,1,14,29],[489,89,1,1,14,29],[506,84,1,1,14,29],[512,91,1,1,14,29],[518,99,1,1,14,29],[524,102,1,1,10,25],[618,96,1,1,10,25],[658,90,1,1,10,25],[672,94,1,1,10,25],[681,102,1,1,11,26],[713,96,1,1,10,25],[720,100,1,1,10,25],[748,92,1,1,14,29],[762,101,1,1,10,25],[814,82,1,1,14,29],[820,93,1,1,14,29],[856,80,1,1,14,29],[846,95,1,1,10,25],[888,74,1,1,12,27],[885,98,1,1,14,29],[944,97,1,1,11,26],[958,81,2,2,11,26],[998,79,2,2,14,29],[994,100,2,2,12,27],[1051,102,1,1,13,28],[1081,101,1,1,10,25],[1124,93,1,1,14,29],[1121,97,1,1,14,29],[1126,101,1,1,14,29],[1134,101,1,1,10,25],[1143,97,1,1,10,25],[1157,92,1,1,14,29],[1166,89,1,1,13,28],[1179,94,1,1,10,25],[1212,67,1,1,13,28],[1246,58,1,1,14,29],[1325,78,2,2,11,26],[1388,82,1,1,12,27],[1382,103,1,1,14,29],[1410,99,1,1,12,27],[1458,91,1,1,13,28],[1490,95,1,1,14,29],[1493,99,1,1,11,26],[1522,93,1,1,14,29],[1553,97,1,1,14,29],[1582,102,1,1,14,29],[1617,88,2,2,13,28],[1640,83,1,1,14,29],[1634,101,1,1,14,29],[1680,80,2,2,14,29],[1716,91,1,1,14,29],[1726,88,1,1,14,29],[1773,89,1,1,13,28],[1797,81,1,1,14,29],[1797,105,1,1,13,28],[1825,96,1,1,14,29],[1843,89,1,1,14,29],[1857,98,1,1,14,29],[1872,94,1,1,14,29],[1887,96,1,1,14,29],[1931,96,1,1,10,25],[1970,88,1,1,14,29],[1987,88,1,1,14,29],[1985,92,1,1,14,29],[2005,94,1,1,13,28],[2005,98,1,1,13,28],[2024,79,2,2,12,27],[2069,71,1,1,11,26],[2069,95,1,1,11,26],[2079,83,1,1,13,28],[2092,92,1,1,14,29],[2098,88,1,1,14,29],[2104,84,1,1,14,29],[2143,91,2,2,14,29],[2149,86,1,1,14,29],[2168,91,2,2,12,27],[2180,92,1,1,14,29],[2195,88,1,1,14,29],[2225,83,1,1,13,28],[2285,92,1,1,14,29],[2279,98,1,1,14,29],[2282,102,1,1,12,27],[2329,96,1,1,11,26],[2359,99,2,2,14,29],[2396,98,1,1,14,29],[2397,102,1,1,14,29],[2436,101,1,1,10,25],[2460,93,1,1,14,29],[2472,92,1,1,12,27],[2507,99,1,1,14,29],[2518,104,1,1,10,25],[1257,48,1,1,5,20],[1266,45,1,1,5,20],[1266,75,1,1,5,20],[1241,52,1,1,13,28],[1231,58,1,1,13,28],[1238,62,1,1,13,28],[1231,68,1,1,14,29],[1225,74,1,1,14,29],[1240,78,1,1,14,29],[1238,86,1,1,13,28],[1239,92,1,1,13,28],[1232,98,1,1,14,29],[1292,48,1,1,14,29],[1291,56,1,1,14,29],[1287,64,1,1,14,29],[1298,70,1,1,11,26],[1292,78,1,1,14,29],[1291,86,1,1,14,29],[1298,92,1,1,14,29],[1295,100,1,1,14,29],[1302,84,2,2,10,25]]};
  const TWINKLE = [0.3, 0.65, 1, 1, 1, 0.65, 0.3, 0]; // the light of a star, step by step
  const STEP = 150; // milliseconds
  const PAUSE = [5000, 9000];
  const METEORS = [90000, 210000];
  const STARS = 9, GLINTS = 3, SWITCHES = 3, WINDOWS = 15;
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let host = null, parts = null, timer = 0, used = true, turn = 0, nextMeteor = 0;

  const between = (low, high) => low + Math.random() * (high - low);
  const whole = (low, high) => Math.floor(between(low, high));
  const pick = (list) => list[whole(0, list.length)];
  const px = (number) => `calc(var(--backdrop-pixel)*${number})`;
  const now = () => performance.now();

  function build() {
    const make = (kind, count) =>
      Array.from({ length: count }, () => {
        const part = document.createElement("i");
        part.className = `br-living-${kind}`;
        return host.appendChild(part);
      });
    host.replaceChildren();
    parts = {
      windows: make("window", WINDOWS),
      glints: make("glint", GLINTS),
      stars: make("star", STARS),
      meteor: make("meteor", 1)[0],
    };
  }

  /** Whether only the scenery is at this point of the window: no card, no picture and no text. */
  function open(x, y) {
    const backdrop = host.parentElement;
    let element = document.elementFromPoint(x, y);
    if (!element || !backdrop.contains(element)) return false;
    for (; element !== backdrop; element = element.parentElement) {
      const style = getComputedStyle(element);
      if (style.backgroundColor !== "rgba(0, 0, 0, 0)" || style.backgroundImage !== "none") return false;
      if ([...element.childNodes].some((node) => node.nodeType === 3 && node.data.trim())) return false;
      if (element.matches("img,svg,svg *,canvas,video,iframe,input,select,textarea,button")) return false;
    }
    return true;
  }

  /** What can be seen of the scenery: its box in the window, and the size of a pixel of the drawing. */
  function view() {
    const box = host.getBoundingClientRect();
    const pixel = parseFloat(getComputedStyle(host).getPropertyValue("--backdrop-pixel"));
    return { box, pixel, middle: box.left + box.width / 2, city: box.bottom - DATA.height * pixel };
  }

  /** The place of something in the city, measured from the middle of the foot of the page. */
  function inCity(part, x, y) {
    part.style.left = `calc(50% + ${px(x - DATA.width / 2)})`;
    part.style.top = `calc(100% - ${px(DATA.height - y)})`;
  }

  function chooseStars({ box, pixel, middle, city }) {
    const bottom = Math.min(innerHeight, city);
    const top = Math.max(0, box.top);
    const chosen = [];
    for (let tries = 0; bottom > top && tries < 60 && chosen.length < STARS; tries++) {
      const [width, height, stars] = pick(DATA.tiles);
      const [x, y, tint] = pick(stars);
      // The tile is repeated from the middle of the top of the page.
      const left = x - width / 2 + width * whole(-3, 4);
      const down = y + height * whole(0, Math.ceil((bottom - box.top) / pixel / height));
      const [seenX, seenY] = [middle + left * pixel, box.top + down * pixel];
      if (seenX < 0 || seenX >= innerWidth || seenY < top || seenY >= bottom || !open(seenX, seenY)) continue;
      const part = parts.stars[chosen.length];
      part.style.left = `calc(50% + ${px(left)})`;
      part.style.top = px(down);
      part.style.color = DATA.tints[tint];
      chosen.push(part);
    }
    return chosen;
  }

  function chooseGlints({ pixel, middle, city }) {
    return parts.glints.filter((part) => {
      const x = whole(-innerWidth / 2 / pixel, innerWidth / 2 / pixel);
      const y = whole(DATA.water + 5, DATA.water + 30);
      if (!open(middle + x * pixel, city + y * pixel)) return false;
      inCity(part, x + DATA.width / 2, y);
      return true;
    });
  }

  /** Somebody comes home, somebody goes to bed: a window changes at once, as a light does. */
  function switchWindows({ pixel, middle, city }) {
    for (let count = 0; count < SWITCHES; count++) {
      const part = parts.windows[turn++ % WINDOWS];
      if (part.style.opacity === "1") {
        part.style.opacity = "0";
        continue;
      }
      for (let tries = 0; tries < 20; tries++) {
        const [x, y, width, height, night, day] = pick(DATA.windows);
        if (!open(middle + (x - DATA.width / 2) * pixel, city + y * pixel)) continue;
        inCity(part, x, y);
        part.style.width = px(width);
        part.style.height = px(height);
        part.style.setProperty("--br-night", DATA.colors[night]);
        part.style.setProperty("--br-day", DATA.colors[day]);
        part.style.opacity = "1";
        break;
      }
    }
  }

  function twinkle(lights, step = 0) {
    const last = TWINKLE.length + 2;
    lights.forEach((part, number) => {
      const light = TWINKLE[step - (number % 3)];
      if (light !== undefined) part.style.opacity = light;
    });
    if (step + 1 < last) setTimeout(twinkle, STEP, lights, step + 1);
    else plan();
  }

  function shoot({ box, pixel, city }, step = 0) {
    const part = parts.meteor;
    if (step === 0) {
      part.style.left = `${between(0.25, 0.85) * 100}%`;
      const sky = Math.min(innerHeight, city) - Math.max(0, box.top);
      part.style.top = `${Math.max(0, -box.top) + between(0.02, 0.3) * sky}px`;
    }
    const steps = 12;
    part.style.opacity = step === steps ? 0 : Math.min(1, (step + 1) / 3, (steps - step) / 5);
    part.style.transform = `translate(${px(-9 * step)},${px(3 * step)})`;
    if (step < steps) setTimeout(shoot, 50, { box, pixel, city }, step + 1);
    else plan();
  }

  function moment() {
    timer = 0;
    const found = document.querySelector(".br-living");
    if (found !== host || (host && !host.firstChild)) {
      host = found;
      if (host) build();
    }
    if (!host || !host.clientWidth) return plan(); // no such page now, or a theme without the city
    const seen = view();
    const { box, city } = seen;
    if (box.bottom <= 0 || box.top >= innerHeight) return plan();
    const cityShows = city + DATA.roofs * seen.pixel < innerHeight;
    if (cityShows) switchWindows(seen);
    if (now() > nextMeteor) {
      const first = !nextMeteor;
      nextMeteor = now() + between(...METEORS);
      if (!first && city - Math.max(0, box.top) > 200) return shoot(seen);
    }
    const lights = [...chooseStars(seen), ...(cityShows ? chooseGlints(seen) : [])];
    if (lights.length) twinkle(lights);
    else plan();
  }

  /** The next moment comes after a pause, unless nobody looks. */
  function plan() {
    clearTimeout(timer);
    timer = used && !document.hidden && !still.matches ? setTimeout(moment, between(...PAUSE)) : 0;
  }

  function wake(event) {
    if (event.type === "blur") used = false;
    if (event.type === "focus") used = true;
    if (!timer || !used || document.hidden || still.matches) plan();
  }

  addEventListener("blur", wake);
  addEventListener("focus", wake);
  document.addEventListener("visibilitychange", wake);
  still.addEventListener("change", wake);
  plan();
})();
