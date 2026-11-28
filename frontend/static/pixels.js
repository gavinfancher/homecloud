// Pixel icons, drawn from small text grids so they stay crisp at any size.
//   #  full colour (currentColor)    +  mid tone    -  faint    .  empty
// Any element with data-px="<name>" gets that icon; data-px-size sets its width in px.

const PIXELS = (() => {
  const ART = {
    cloud: [
      '....###.....',
      '...#####.##.',
      '.##########.',
      '############',
      '############',
      '.##########.',
    ],
    server: [
      '########',
      '#.....+#',
      '########',
      '#.....+#',
      '########',
      '#.....+#',
      '########',
    ],
    home: [
      '...##...',
      '..####..',
      '.######.',
      '########',
      '.##..##.',
      '.##..##.',
      '.##..##.',
    ],
    grid: [
      '##.##.++',
      '##.##.++',
      '........',
      '##.++.--',
      '##.++.--',
      '........',
      '++.--.--',
      '++.--.--',
    ],
    layers: [
      '...##...',
      '.##..##.',
      '#......#',
      '.######.',
      '+......+',
      '.++++++.',
      '-......-',
      '.------.',
    ],
    plus: [
      '...##...',
      '...##...',
      '...##...',
      '########',
      '########',
      '...##...',
      '...##...',
      '...##...',
    ],
    monitor: [
      '########',
      '#......#',
      '#......#',
      '#......#',
      '########',
      '...##...',
      '.######.',
    ],
    door: [
      '######..',
      '#....#..',
      '#....#.#',
      '#...+###',
      '#....#.#',
      '#....#..',
      '######..',
    ],
    chip: [
      '.#.#.#.',
      '#######',
      '.#+++#.',
      '##+++##',
      '.#+++#.',
      '#######',
      '.#.#.#.',
    ],
    bolt: [
      '....###',
      '...###.',
      '..###..',
      '.######',
      '...###.',
      '..###..',
      '.##....',
      '#......',
    ],
    pulse: [
      '..........',
      '...#......',
      '..#.#.....',
      '#.#.#..#.#',
      '.#...#.#.#',
      '.....#.#..',
      '......#...',
    ],
    bars: [
      '......##',
      '......##',
      '...##.##',
      '...##.##',
      '##.##.##',
      '##.##.##',
      '--------',
    ],
    ubuntu: [
      '..####..',
      '.#....#.',
      '#..##..#',
      '#.#..#.#',
      '#.#..#.#',
      '#..##..#',
      '.#....#.',
      '..####..',
    ],
    windows: [
      '###.###',
      '###.###',
      '###.###',
      '.......',
      '###.###',
      '###.###',
      '###.###',
    ],
    // Hero art: a window frame with a plus, and loose squares settling into place.
    newvm: [
      '..............----',
      '.############.--..',
      '.#..........#.....',
      '.#....##....#..++.',
      '.#....##....#..++.',
      '.#..######..#.....',
      '.#..######..#.##..',
      '.#....##....#.##..',
      '.#....##....#.....',
      '.#..........#.....',
      '.############.....',
      '..................',
    ],
    // A rack: three machines, their lights in different states.
    rack: [
      '##################',
      '#................#',
      '#.############...#',
      '#.#....+.....#.#.#',
      '#.############...#',
      '#................#',
      '#.############...#',
      '#.#....+.....#.+.#',
      '#.############...#',
      '#................#',
      '#.############...#',
      '#.#....+.....#.-.#',
      '#.############...#',
      '##################',
    ],
  };

  const TONE = { '#': 1, '+': 0.55, '-': 0.22 };
  const NS = 'http://www.w3.org/2000/svg';

  function svg(name, width) {
    const rows = ART[name];
    if (!rows) return null;
    const w = Math.max(...rows.map(r => r.length)), h = rows.length;
    const s = document.createElementNS(NS, 'svg');
    s.setAttribute('viewBox', `0 0 ${w} ${h}`);
    s.setAttribute('width', width);
    s.setAttribute('height', Math.round(width * h / w));
    s.setAttribute('aria-hidden', 'true');
    s.setAttribute('shape-rendering', 'crispEdges');
    s.setAttribute('class', 'px');
    // Big art gets visible gaps between pixels; small icons stay solid so they read clearly.
    const gap = width / w >= 6 ? 0.14 : 0;
    rows.forEach((row, y) => [...row].forEach((ch, x) => {
      if (!TONE[ch]) return;
      const r = document.createElementNS(NS, 'rect');
      r.setAttribute('x', x + gap / 2); r.setAttribute('y', y + gap / 2);
      r.setAttribute('width', 1 - gap); r.setAttribute('height', 1 - gap);
      r.setAttribute('fill', 'currentColor');
      if (TONE[ch] < 1) r.setAttribute('fill-opacity', TONE[ch]);
      s.append(r);
    }));
    return s;
  }

  function paint(root = document) {
    for (const node of root.querySelectorAll('[data-px]')) {
      if (node.firstChild) continue;
      const icon = svg(node.dataset.px, +(node.dataset.pxSize || 16));
      if (icon) node.append(icon);
    }
  }

  return { svg, paint };
})();

PIXELS.paint();
