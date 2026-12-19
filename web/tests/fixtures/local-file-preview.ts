export function samplePdf() {
  const contents = [
    '0.12 0.30 0.47 rg',
    'BT /F1 26 Tf 42 716 Td (Rollout Brief) Tj ET',
    '0.22 0.28 0.33 rg',
    'BT /F1 15 Tf 42 668 Td 23 TL',
    '(Release summary) Tj',
    'T* (Confirm staging sign-off and review rollback owners.) Tj',
    'T* (Start with 10% of traffic and monitor the dashboard.) Tj',
    'T* (Expand after the scheduled checkpoint.) Tj',
    'ET',
  ].join('\n');
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 512 768] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
    `<< /Length ${contents.length} >>\nstream\n${contents}\nendstream`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
  ];
  let body = '%PDF-1.4\n';
  const offsets = objects.map((object, index) => {
    const offset = String(body.length).padStart(10, '0');
    body += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return `${offset} 00000 n \n`;
  });
  return Buffer.from(body + `xref\n0 6\n0000000000 65535 f \n${offsets.join('')}trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n${body.length}\n%%EOF\n`);
}
