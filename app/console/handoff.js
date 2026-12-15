/* What one page leaves for the page it sends the reader to. The receiving page takes it and clears it. */

export const handoff = {
  trace: '', // the trace to open on Request traces
  manual: null, // {request, complete}: a recorded call to fill the manual request form with
};
