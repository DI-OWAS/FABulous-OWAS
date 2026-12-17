`default_nettype none

module eFPGA_Config #(
    parameter integer NumberOfRows    = 16,
    parameter integer RowSelectWidth  = 5,
    parameter integer FrameBitsPerRow = 32,
    parameter integer desync_flag     = 20
) (
    input  wire                       CLK,
    input  wire                       resetn,
    // External UART configuration port
    input  wire                       Rx,
    // Parallel AXI configuration port
    input  wire [31:0]                SelfWriteData,
    input  wire                       SelfWriteStrobe,
    output wire                       SelfWriteReady,
    // Clear strobes from Manager (GLOBAL_CLR)
    input  wire                       AxiCfgClr,
    input  wire                       UartCfgClr,
    // Configuration activity & completion status outputs
    output wire                       CfgInProgressLED,
    output wire                       AxiCfgInProgress,
    output wire                       UartCfgInProgress,
    output reg                        AxiConfigured,
    output reg                        UartConfigured,
    output reg                        LastCfgSrc,
    output wire [1:0]                 CfgFsmState,
    // Internal fabric frame bus outputs
    output wire [31:0]                ConfigWriteData,
    output wire                       ConfigWriteStrobe,
    output wire [FrameBitsPerRow-1:0] FrameAddressRegister,
    output wire                       LongFrameStrobe,
    output wire [RowSelectWidth-1:0]  RowSelect
);

    wire [7:0]  Command;
    wire [31:0] UART_WriteData;
    wire        UART_WriteStrobe;
    wire        UART_ComActive;
    wire        fsm_reset;
    wire        cfg_done_pulse;

    reg         active_src_is_uart_q;

    config_UART INST_config_UART (
        .CLK          (CLK),
        .reset_n      (resetn),
        .Rx           (Rx),
        .CfgDonePulse (cfg_done_pulse),
        .WriteData    (UART_WriteData),
        .ComActive    (UART_ComActive),
        .WriteStrobe  (UART_WriteStrobe),
        .Command      (Command)
    );

    // Configuration port priority: External UART > Parallel AXI
    assign ConfigWriteData   = UART_ComActive ? UART_WriteData   : SelfWriteData;
    assign ConfigWriteStrobe = UART_ComActive ? UART_WriteStrobe : SelfWriteStrobe;
    assign fsm_reset         = UART_ComActive;

    ConfigFSM #(
        .NumberOfRows    (NumberOfRows),
        .RowSelectWidth  (RowSelectWidth),
        .FrameBitsPerRow (FrameBitsPerRow),
        .desync_flag     (desync_flag)
    ) ConfigFSM_inst (
        .CLK                    (CLK),
        .reset_n                (resetn),
        .write_data             (ConfigWriteData),
        .write_strobe           (ConfigWriteStrobe),
        .fsm_reset              (fsm_reset),
        .frame_address_register (FrameAddressRegister),
        .long_frame_strobe      (LongFrameStrobe),
        .row_select             (RowSelect),
        .fsm_state_o            (CfgFsmState),
        .cfg_done_pulse_o       (cfg_done_pulse),
        .cfg_ready_o            (SelfWriteReady)
    );

    always @(posedge CLK, negedge resetn) begin : P_CfgStatus
        if (!resetn) begin
            active_src_is_uart_q <= 1'b0;
            AxiConfigured        <= 1'b0;
            UartConfigured       <= 1'b0;
            LastCfgSrc           <= 1'b0;
        end else begin
            if (UART_ComActive) begin
                active_src_is_uart_q <= 1'b1;
            end else if ((CfgFsmState == 2'd0) && !LongFrameStrobe && SelfWriteStrobe) begin
                active_src_is_uart_q <= 1'b0;
            end

            if (cfg_done_pulse && !active_src_is_uart_q) begin
                AxiConfigured <= 1'b1;
                LastCfgSrc    <= 1'b0;
            end else if (AxiCfgClr) begin
                AxiConfigured <= 1'b0;
            end

            if (cfg_done_pulse && active_src_is_uart_q) begin
                UartConfigured <= 1'b1;
                LastCfgSrc     <= 1'b1;
            end else if (UartCfgClr) begin
                UartConfigured <= 1'b0;
            end
        end
    end

    wire fsm_active          = (CfgFsmState != 2'd0) || LongFrameStrobe || cfg_done_pulse;
    assign AxiCfgInProgress  = (!UART_ComActive) && ((fsm_active && !active_src_is_uart_q) || SelfWriteStrobe);
    assign UartCfgInProgress = UART_ComActive || (fsm_active && active_src_is_uart_q);
    assign CfgInProgressLED  = AxiCfgInProgress || UartCfgInProgress;

endmodule
`resetall
