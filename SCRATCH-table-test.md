# A: width=100% and th widths

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">Workload</th>
      <th align="left" width="20%">Narwhal</th>
      <th align="left" width="20%">Dynamo Planner</th>
      <th align="left" width="20%">Ray Serve LLM</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>Chat and documents</td><td><b>76.2%</b></td><td>56.8%</td><td>51.7%</td></tr>
    <tr><td>Mixed</td><td><b>45.6%</b></td><td>21.7%</td><td>37.1%</td></tr>
  </tbody>
</table>

# B: A plus a spacer row of non-breaking spaces

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">Workload&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;</th>
      <th align="left" width="20%">Narwhal&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;</th>
      <th align="left" width="20%">Dynamo Planner&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;</th>
      <th align="left" width="20%">Ray Serve LLM&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>Chat and documents</td><td><b>76.2%</b></td><td>56.8%</td><td>51.7%</td></tr>
    <tr><td>Mixed</td><td><b>45.6%</b></td><td>21.7%</td><td>37.1%</td></tr>
  </tbody>
</table>

# C: the SLO sentence as a full-width footer row

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">Workload</th>
      <th align="left" width="20%">Narwhal</th>
      <th align="left" width="20%">Dynamo Planner</th>
      <th align="left" width="20%">Ray Serve LLM</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>Chat and documents</td><td><b>76.2%</b></td><td>56.8%</td><td>51.7%</td></tr>
    <tr><td>Mixed</td><td><b>45.6%</b></td><td>21.7%</td><td>37.1%</td></tr>
  </tbody>
  <tfoot>
    <tr><td colspan="4">Share of offered requests that met the SLO, with prefix caching on: a first token within 2.1 s and at most 45 ms per output token. The evaluation ran Narwhal v0.1.0, Dynamo Planner and Ray Serve LLM on identical six-engine hardware.</td></tr>
  </tfoot>
</table>
