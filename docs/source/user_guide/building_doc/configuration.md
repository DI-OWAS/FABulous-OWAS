(fabric-configuration)=
# Fabric configuration

FABulous fabrics offer a 32-bit wide configuration port which can either be driven directly by e.g. a CPU or bus or by a configuration adapter. The Verilog project template has a UART adapter; the VHDL template additionally has a custom bitbang adapter.

## Parallel Port

Configuration data is written directly into the fabric through a 32-bit
parallel port, rather than shifted in bit-serially. This is the main configuration interface which is also used by the configuration adapters.

- **Signals:** `SelfWriteData` (32-bit data bus), `SelfWriteStrobe` (write strobe),
  `SelfWriteReady` (Verilog template only, see below)
- **Bus width:** 32 bits - each transfer loads 4 bytes of the bitstream
- **Timing:** Data must be valid on the bus for at least one clock cycle before `SelfWriteStrobe` is asserted, and held stable while the strobe is high.
- **Backpressure (Verilog template):** after the last row of a frame, the
  configuration FSM stalls for 3 clock cycles while the frame is written.
  `SelfWriteReady` is low during the stall and a strobe in that time is dropped,
  so a writer faster than one word every 4 cycles must wait for `SelfWriteReady`.
- **Priority:** a UART transfer preempts the port; parallel writes during it are
  ignored. `SelfWriteReady` stays high meanwhile so a bus master is never
  stalled for a whole UART upload; check `UartCfgInProgress` before starting a
  parallel transfer and `AxiConfigured`/`LastCfgSrc` after it.

## Configuration Adapters

To allow configuration from outside of a chip, a bitstream can be uploaded over a UART or, in the VHDL template, a custom bitbang protocol.

###  UART

The configuration is sent to the fabric bit-by-bit over a UART link on `Rx` (since the adapter does not transmit anything, it's technically just a "UAR"),
decoded, and assembled into 32-bit words that feed the configuration port.

- **Signals:** `Rx` (UART input), `WriteData` (32-bit, output to the parallel
  config port), `WriteStrobe`, `Command` (decoded command byte), `ComActive`;
  the VHDL template also has `ReceiveLED`
- **Frame format:** standard UART frame — 1 start bit, 8 data bits, 1 stop bit
- **Baud rate (Verilog template):** detected automatically from the `0x00, 0xAA`
  bytes of the header (`AutoBaud = 1`), so any rate up to about `f_CLK / 16`
  works without a rebuild. `ComRate = f_CLK / Baudrate - 1` is the start and
  fallback value (default `217`)
- **Baud rate (VHDL template):** fixed by `ComRate = f_CLK / Baudrate` (default
  `217`, e.g. 25 MHz / 115200 baud)
- **Encoding modes:** `auto`, `hex` (2 ASCII hex chars per byte), or `bin`
  (raw byte), selected by the `Mode` parameter or auto-detected from the
  command byte
- **Framing:** each transfer begins with a fixed ID header and a command
  byte before data bytes are accepted
- **Word assembly:** 4 received bytes are packed into one `WriteData` word,
  then `WriteStrobe` pulses once per word, as the configuration interface expects
- **Integrity check (VHDL template):** a running checksum is accumulated over
  the data and validated against an expected checksum value
- **Timeout:** an inactivity timeout resets the receiver to idle if no data
  arrives mid-transfer. In the Verilog template it is 8192 bit times during a
  transfer and 32 bit times after the bitstream's desync word, and the
  configuration FSM resets when the UART gives the port back, so the next
  parallel transfer starts clean

### Status outputs (Verilog template)

`eFPGA_Config` reports on the configuration, and the top wrapper exposes these
ports:

- `CfgInProgressLED`, `AxiCfgInProgress`, `UartCfgInProgress`: a transfer over
  either or one source is running
- `AxiConfigured`, `UartConfigured`: sticky, set when a transfer from that source
  completes (desync word after at least one frame); cleared by the `AxiCfgClr`
  and `UartCfgClr` inputs
- `LastCfgSrc`: source of the last completed transfer (`0` parallel, `1` UART)
- `CfgFsmState`: the configuration FSM state

The top wrapper takes its configuration ports from the project's
`Fabric/eFPGA_Config.v`, so a project can change this interface without
changing FABulous.

### Bitbang (VHDL template)

The bitbang adapter offers a quick asynchronous serial configuration port interface that is ideal for configuring the fabric via a microcontroller. The idea of the protocol is as follows:

:::{figure} ./figs/bitbang1.*
:align: center
:alt: Bitbang description
:::

- **Signals:** `s_clk` and `s_data`, as well as a one-cycle strobe output (active 1).
- **Protocol:** Data is sampled on each rising edge of `s_clk`, and control is sampled on the falling edge.
- **Word assembly:** Both values get shifted in a separate register; if the control register sees the bit-pattern x"FAB0", it samples the data shift register into a hold register and issues a one-cycle strobe output (active 1).

The next figure shows the enable generation (and input sampling) for generating the enable signals for

- the control shift register and
- the data shift register.

:::{figure} ./figs/bitbang2.*
:align: center
:alt: An illustration of the signals used in the custom bitbang protocol as well as the decoding of these signals.
:::
